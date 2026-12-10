"""SQL-backed Mongo-style document store.

This is intentionally a compatibility layer: existing routers keep using the
same collection API, while Postgres/MySQL/SQLite store documents as JSON rows.
It is not a replacement for schema migrations on relational services.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
from collections import OrderedDict
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Iterable

from bson import ObjectId
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, Text, UniqueConstraint, create_engine, delete, select, text, update
from sqlalchemy.engine import Engine


def normalize_sql_url(url: str, provider: str | None = None) -> str:
    u = (url or "").strip()
    low = u.lower()
    if low.startswith("file:"):
        path = u[5:]
        if path.startswith("./") or path.startswith("../"):
            path = path.replace("/", "\\") if "\\" in u else path
        return "sqlite:///" + path.lstrip("/")
    if low.startswith(("postgres://", "postgresql://", "postgresql+", "postgres+")):
        if "+" not in low.split("://", 1)[0]:
            return "postgresql+psycopg://" + u.split("://", 1)[1]
        return u
    if low.startswith(("mysql://", "mysql+")):
        if "+" not in low.split("://", 1)[0]:
            return "mysql+pymysql://" + u.split("://", 1)[1]
        return u
    if low.startswith(("sqlite://", "sqlite+")):
        return u
    if provider == "sqlite":
        return "sqlite:///" + u.lstrip("/")
    if provider in {"postgresql", "postgres"}:
        return "postgresql+psycopg://" + u
    if provider == "mysql":
        return "mysql+pymysql://" + u
    return u


def derive_sql_role_url(url: str, suffix: str) -> str:
    """Derive a sibling SQL database URL for SECONDARY/LOCAL roles."""
    u = (url or "").strip()
    low = u.lower()
    if low.startswith("sqlite"):
        base, sep, query = u.partition("?")
        for ext in (".db", ".sqlite", ".sqlite3"):
            if base.lower().endswith(ext):
                stem = base[: -len(ext)]
                return stem + suffix + ext + (sep + query if sep else "")
        return base + suffix + (sep + query if sep else "")
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(u)
        path = parts.path or ""
        if path:
            head, _, last = path.rpartition("/")
            new_path = (head + "/" if head else "/") + last + suffix
        else:
            new_path = "/" + suffix.lstrip("_")
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))
    except Exception:
        return u


def _encode(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return {"$oid": str(value)}
    if isinstance(value, datetime):
        return {"$date": value.isoformat()}
    if isinstance(value, (date, time)) and not isinstance(value, datetime):
        return {"$date": value.isoformat()}
    if isinstance(value, bytes):
        return {"$binary": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Decimal):
        return {"$numberDecimal": str(value)}
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$oid"}:
            return ObjectId(value["$oid"])
        if set(value) == {"$date"}:
            raw = value["$date"]
            if isinstance(raw, (int, float)):
                return datetime.fromtimestamp(raw / 1000 if raw > 10_000_000_000 else raw, tz=timezone.utc)
            try:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                return raw
        if set(value) == {"$binary"}:
            try:
                return base64.b64decode(value["$binary"])
            except Exception:
                return value["$binary"]
        if set(value) == {"$numberDecimal"}:
            try:
                return Decimal(value["$numberDecimal"])
            except Exception:
                return value["$numberDecimal"]
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def _dump(doc: dict[str, Any]) -> str:
    return json.dumps(_encode(doc), separators=(",", ":"), ensure_ascii=False)


def _load(raw: str) -> dict[str, Any]:
    return _decode(json.loads(raw))


def _get_path(doc: Any, path: str) -> Any:
    cur = doc
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return None
        else:
            return None
    return cur


def _path_exists(doc: Any, path: str) -> bool:
    cur = doc
    parts = path.split(".")
    for i, part in enumerate(parts):
        if isinstance(cur, dict):
            if part not in cur:
                return False
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return False
        else:
            return False
    return True


def _set_path(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur.get(part), (dict, list)):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _unset_path(doc: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return
        cur = cur[part]
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)
    elif isinstance(cur, list):
        try:
            cur.pop(int(parts[-1]))
        except Exception:
            pass


def _comparable(value: Any) -> tuple[int, Any]:
    if value is None:
        return (0, "")
    if isinstance(value, bool):
        return (1, int(value))
    if isinstance(value, (int, float, Decimal)):
        return (2, float(value))
    if isinstance(value, (datetime, date, time)):
        return (3, value.isoformat())
    if isinstance(value, (ObjectId, str)):
        return (4, str(value))
    if isinstance(value, (bytes, bytearray)):
        return (5, bytes(value).hex())
    return (6, json.dumps(_encode(value), sort_keys=True, default=str))


def _match_value(actual: Any, condition: Any) -> bool:
    if isinstance(condition, dict) and any(k.startswith("$") for k in condition):
        regex_options = condition.get("$options", "")
        for op, expected in condition.items():
            if op == "$options":
                continue
            if op == "$regex" and "$options" in condition:
                if not _regex_match(expected, actual, regex_options):
                    return False
                continue
            if not _match_operator(actual, op, expected):
                return False
        return True
    if isinstance(actual, list) and not isinstance(condition, (dict, list)):
        return any(_match_value(item, condition) for item in actual)
    return _match_value_scalar(actual, condition)


def _match_value_scalar(actual: Any, expected: Any) -> bool:
    if isinstance(actual, list):
        return any(_match_value_scalar(item, expected) for item in actual)
    if isinstance(expected, (ObjectId, datetime, date)) and not isinstance(actual, type(expected)):
        try:
            if isinstance(expected, ObjectId):
                actual = ObjectId(str(actual))
            elif isinstance(expected, datetime) and isinstance(actual, str):
                actual = datetime.fromisoformat(actual.replace("Z", "+00:00"))
        except Exception:
            return False
    return actual == expected


def _regex_match(pattern: Any, value: Any, options: Any = "") -> bool:
    if not isinstance(value, str):
        return False
    try:
        flags = 0
        opts = str(options or "")
        if "i" in opts:
            flags |= re.I
        if "m" in opts:
            flags |= re.M
        if "s" in opts:
            flags |= re.S
        if "x" in opts:
            flags |= re.X
        if isinstance(pattern, re.Pattern):
            return bool(pattern.search(value))
        return bool(re.search(str(pattern), value, flags))
    except Exception:
        return False


def _match_operator(actual: Any, op: str, expected: Any) -> bool:
    if op == "$eq":
        return _match_value(actual, expected)
    if op == "$ne":
        return not _match_value(actual, expected)
    if op in {"$gt", "$gte", "$lt", "$lte"}:
        try:
            a, e = _comparable(actual), _comparable(expected)
            return {"$gt": a > e, "$gte": a >= e, "$lt": a < e, "$lte": a <= e}[op]
        except Exception:
            return False
    if op == "$in":
        return any(_match_value(actual, item) for item in (expected or []))
    if op == "$nin":
        return not any(_match_value(actual, item) for item in (expected or []))
    if op == "$exists":
        return expected is not False
    if op == "$regex":
        return _regex_match(expected, actual)
    if op == "$options":
        return True
    if op == "$type":
        aliases = {"string": str, "object": dict, "array": list, "int": int, "long": int, "double": float, "decimal": Decimal, "bool": bool, "date": (datetime, date), "objectId": ObjectId, "null": type(None)}
        typ = aliases.get(str(expected).lower(), str(expected))
        if isinstance(typ, tuple):
            return isinstance(actual, typ)
        return isinstance(actual, typ) and not (typ is int and isinstance(actual, bool))
    if op == "$size":
        return isinstance(actual, list) and len(actual) == expected
    if op == "$all":
        return all(_match_value(actual, item) for item in (expected or []))
    if op == "$elemMatch":
        return isinstance(actual, list) and any(isinstance(item, dict) and _match(item, expected) for item in actual)
    if op == "$mod":
        try:
            div, rem = expected
            return int(actual) % int(div) == int(rem)
        except Exception:
            return False
    return False


def _match(doc: dict[str, Any], query: dict[str, Any] | None) -> bool:
    if not query:
        return True
    for key, cond in query.items():
        if key == "$and":
            if not all(_match(doc, q) for q in cond):
                return False
        elif key == "$or":
            if not any(_match(doc, q) for q in cond):
                return False
        elif key == "$nor":
            if any(_match(doc, q) for q in cond):
                return False
        elif key == "$not":
            if _match(doc, {"_tmp": cond}):
                return False
        elif key == "$expr":
            if not _truthy(_eval_expr(cond, doc)):
                return False
        elif key == "$where":
            continue
        else:
            actual = _get_path(doc, key)
            exists = _path_exists(doc, key)
            if isinstance(cond, dict) and "$exists" in cond:
                if bool(cond.get("$exists")) != exists:
                    return False
                rest = {k: v for k, v in cond.items() if k != "$exists"}
                if rest and not _match_value(actual, rest):
                    return False
            elif isinstance(cond, dict) and any(k.startswith("$") for k in cond):
                if not exists and not any(k in {"$exists", "$eq", "$ne"} for k in cond):
                    if not _match_operator(None, "$exists", False):
                        pass
                if not all(_match_operator(actual, op, val) for op, val in cond.items() if op != "$options"):
                    return False
            elif not _match_value(actual, cond):
                return False
    return True


def _truthy(value: Any) -> bool:
    if isinstance(value, (list, tuple, dict, str)):
        return bool(value)
    return value is not None and value is not False


def _eval_expr(expr: Any, doc: dict[str, Any]) -> Any:
    if isinstance(expr, str):
        if expr.startswith("$"):
            return _get_path(doc, expr[1:])
        return expr
    if isinstance(expr, list):
        return [_eval_expr(x, doc) for x in expr]
    if not isinstance(expr, dict):
        return expr
    if len(expr) == 1:
        op, arg = next(iter(expr.items()))
        if op == "$literal":
            return arg
        vals = [_eval_expr(x, doc) for x in (arg if isinstance(arg, list) else [arg])]
        if op == "$toString":
            v = vals[0]
            return "" if v is None else (v.isoformat() if isinstance(v, (datetime, date, time)) else str(v))
        if op == "$ifNull":
            return vals[0] if vals[0] is not None else (vals[1] if len(vals) > 1 else None)
        if op == "$concat":
            return "".join("" if v is None else str(v) for v in vals)
        if op == "$dateToString":
            spec = arg if isinstance(arg, dict) else {}
            dt = _eval_expr(spec.get("date", arg), doc) if isinstance(spec, dict) else vals[0]
            fmt = spec.get("format", "%Y-%m-%d") if isinstance(spec, dict) else "%Y-%m-%d"
            if isinstance(dt, (datetime, date)):
                return dt.strftime(fmt)
            return ""
        if op == "$dateFromString":
            try:
                return datetime.fromisoformat(str(vals[0]).replace("Z", "+00:00"))
            except Exception:
                return None
        if op in {"$year", "$month", "$dayOfMonth", "$hour", "$minute", "$second"}:
            dt = vals[0]
            if isinstance(dt, (datetime, date)):
                return {"$year": dt.year, "$month": dt.month, "$dayOfMonth": dt.day, "$hour": getattr(dt, "hour", 0), "$minute": getattr(dt, "minute", 0), "$second": getattr(dt, "second", 0)}[op]
            return None
        if op == "$size":
            v = vals[0]
            return len(v) if isinstance(v, list) else (0 if v is None else 1)
        if op == "$sum":
            return sum((float(v) for v in vals if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)), 0)
        if op == "$avg":
            nums = [float(v) for v in vals if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)]
            return sum(nums) / len(nums) if nums else None
        if op == "$min":
            return min(vals, key=_comparable, default=None)
        if op == "$max":
            return max(vals, key=_comparable, default=None)
        if op == "$first":
            return vals[0] if vals else None
        if op == "$last":
            return vals[-1] if vals else None
        if op == "$eq": return vals[0] == vals[1] if len(vals) > 1 else False
        if op == "$ne": return vals[0] != vals[1] if len(vals) > 1 else False
        if op == "$gt": return _comparable(vals[0]) > _comparable(vals[1]) if len(vals) > 1 else False
        if op == "$gte": return _comparable(vals[0]) >= _comparable(vals[1]) if len(vals) > 1 else False
        if op == "$lt": return _comparable(vals[0]) < _comparable(vals[1]) if len(vals) > 1 else False
        if op == "$lte": return _comparable(vals[0]) <= _comparable(vals[1]) if len(vals) > 1 else False
        if op == "$and": return all(_truthy(v) for v in vals)
        if op == "$or": return any(_truthy(v) for v in vals)
        if op == "$not": return not _truthy(vals[0] if vals else None)
        if op == "$in": return any(_match_value(vals[0] if vals else None, item) for item in (vals[1] if len(vals) > 1 and isinstance(vals[1], list) else []))
        if op == "$cond":
            c = arg if isinstance(arg, dict) else {}
            branch = "then" if _truthy(_eval_expr(c.get("if"), doc)) else "else"
            return _eval_expr(c.get(branch), doc)
        if op in {"$add", "$subtract", "$multiply", "$divide"}:
            try:
                nums = [float(v) for v in vals]
                if op == "$add": return sum(nums)
                if op == "$subtract": return nums[0] - nums[1]
                if op == "$multiply": return nums[0] * nums[1]
                return nums[0] / nums[1] if nums[1] else None
            except Exception:
                return None
        if op in {"$floor", "$ceil", "$round"}:
            try:
                import math
                return {"$floor": math.floor, "$ceil": math.ceil, "$round": round}[op](float(vals[0]))
            except Exception:
                return vals[0] if vals else None
    return {k: _eval_expr(v, doc) for k, v in expr.items()}


def _apply_update(doc: dict[str, Any], update: dict[str, Any], upsert: bool = False, is_insert: bool = False) -> tuple[dict[str, Any], bool, bool]:
    new = copy.deepcopy(doc)
    if not any(str(k).startswith("$") for k in update):
        replacement = copy.deepcopy(update)
        if "_id" in doc:
            replacement["_id"] = doc["_id"]
        return replacement, True, False
    changed = False
    inserted = is_insert
    for op, fields in update.items():
        if not isinstance(fields, dict):
            continue
        for path, value in fields.items():
            if op == "$set":
                _set_path(new, path, _decode(_encode(copy.deepcopy(value))))
                changed = True
            elif op == "$setOnInsert" and is_insert:
                _set_path(new, path, _decode(_encode(copy.deepcopy(value))))
                changed = True
            elif op == "$unset":
                _unset_path(new, path)
                changed = True
            elif op in {"$inc", "$mul"}:
                cur = _get_path(new, path)
                try:
                    cur_num = float(cur or 0)
                    delta = float(value)
                    res = cur_num + delta if op == "$inc" else cur_num * delta
                    res = int(res) if res.is_integer() and isinstance(cur, int) else res
                    _set_path(new, path, res)
                    changed = True
                except Exception:
                    pass
            elif op == "$currentDate":
                _set_path(new, path, datetime.now(timezone.utc))
                changed = True
            elif op == "$rename":
                old = _get_path(new, path)
                if old is not None:
                    _set_path(new, str(value), old)
                    _unset_path(new, path)
                    changed = True
            elif op in {"$push", "$addToSet"}:
                cur = _get_path(new, path)
                if not isinstance(cur, list):
                    cur = [] if cur is None else [cur]
                items = value.get("$each", [value]) if isinstance(value, dict) and "$each" in value else [value]
                for item in items:
                    if op == "$push" or _encode(item) not in [_encode(x) for x in cur]:
                        cur.append(_decode(_encode(copy.deepcopy(item))))
                _set_path(new, path, cur)
                changed = True
            elif op == "$pull":
                cur = _get_path(new, path)
                if isinstance(cur, list):
                    def keep(item):
                        if isinstance(value, dict) and any(str(k).startswith("$") for k in value):
                            return not _match_value(item, value)
                        return not _match_value_scalar(item, value)
                    new_list = [x for x in cur if keep(x)]
                    if len(new_list) != len(cur):
                        _set_path(new, path, new_list)
                        changed = True
            elif op == "$pop":
                cur = _get_path(new, path)
                if isinstance(cur, list) and cur:
                    cur.pop() if value == -1 else cur.pop(0)
                    changed = True
            elif op == "$pullAll":
                cur = _get_path(new, path)
                if isinstance(cur, list):
                    vals = value if isinstance(value, list) else [value]
                    new_list = [x for x in cur if not any(_match_value_scalar(x, v) for v in vals)]
                    if len(new_list) != len(cur):
                        _set_path(new, path, new_list)
                        changed = True
    if upsert and not doc:
        inserted = True
    return new, changed, inserted


class _Result:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class InsertOneResult(_Result):
    def __init__(self, inserted_id):
        super().__init__(inserted_id=inserted_id, acknowledged=True)


class InsertManyResult(_Result):
    def __init__(self, inserted_ids):
        super().__init__(inserted_ids=inserted_ids, acknowledged=True)


class UpdateResult(_Result):
    pass


class DeleteResult(_Result):
    pass


class SqlCursor:
    def __init__(self, docs: list[dict[str, Any]]):
        self._docs = list(docs)
        self._index = 0

    def sort(self, key_or_list: Any, direction: Any = None) -> "SqlCursor":
        if isinstance(key_or_list, dict):
            spec = [(k, v) for k, v in key_or_list.items()]
        elif isinstance(key_or_list, (list, tuple)):
            spec = []
            for item in key_or_list:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    spec.append((item[0], item[1]))
                elif isinstance(item, str):
                    spec.append((item, direction if direction is not None else 1))
        else:
            spec = [(str(key_or_list), direction if direction is not None else 1)]
        for path, direction_value in reversed(spec):
            self._docs.sort(key=lambda d, p=path: _comparable(_get_path(d, p)) if _get_path(d, p) is not None else (0, ""), reverse=(direction_value == -1))
        self._index = 0
        return self

    def limit(self, n: int) -> "SqlCursor":
        self._docs = self._docs[: max(0, int(n))]
        return self

    def skip(self, n: int) -> "SqlCursor":
        self._docs = self._docs[max(0, int(n)):]
        return self

    def batch_size(self, n: int) -> "SqlCursor":
        return self

    def max_time_ms(self, n: int) -> "SqlCursor":
        return self

    def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        if length is None:
            return list(self._docs)
        return list(self._docs[: max(0, int(length))])

    def __iter__(self):
        return iter(self._docs)

    def __aiter__(self):
        return self._aiter()

    async def _aiter(self):
        for doc in self._docs:
            yield copy.deepcopy(doc)

    def __next__(self):
        if self._index >= len(self._docs):
            raise StopIteration
        doc = self._docs[self._index]
        self._index += 1
        return doc

    async def next(self):
        try:
            return self.__next__()
        except StopIteration:
            return None

    async def try_next(self):
        return await self.next()

    async def fetch_next(self):
        return await self.next()

    def rewind(self):
        self._index = 0
        return self

    def close(self):
        return None

    @property
    def alive(self):
        return self._index < len(self._docs)


class SqlDocumentCollection:
    def __init__(self, store: "SqlDocumentStore", name: str):
        self.store = store
        self.name = name
        self._indexes: dict[str, list] = {}

    def _all_docs(self) -> list[dict[str, Any]]:
        with self.store.engine.connect() as conn:
            rows = conn.execute(select(self.store.table.c.document).where(self.store.table.c.collection_name == self.name)).fetchall()
        return [_load(row[0]) for row in rows]

    def _doc_id(self, doc: dict[str, Any]) -> str:
        value = doc.get("_id")
        return str(value) if value is not None else ""

    def _upsert(self, doc: dict[str, Any]) -> None:
        encoded = _dump(doc)
        doc_id = self._doc_id(doc)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self.store.engine.begin() as conn:
            row = conn.execute(select(self.store.table.c.id).where(self.store.table.c.collection_name == self.name, self.store.table.c.doc_id == doc_id)).first()
            if row:
                conn.execute(update(self.store.table).where(self.store.table.c.id == row[0]).values(document=encoded, updated_at=now))
            else:
                conn.execute(self.store.table.insert().values(collection_name=self.name, doc_id=doc_id, document=encoded, created_at=now, updated_at=now))

    def _delete_id(self, doc_id: str) -> None:
        with self.store.engine.begin() as conn:
            conn.execute(delete(self.store.table).where(self.store.table.c.collection_name == self.name, self.store.table.c.doc_id == doc_id))

    def _check_unique(self, doc: dict[str, Any], exclude_id: str | None = None) -> None:
        for spec in self._indexes.values():
            if not spec.get("unique"):
                continue
            keys = spec["keys"]
            candidate = tuple(_encode(_get_path(doc, k)) for k in keys)
            for other in self._all_docs():
                if exclude_id is not None and self._doc_id(other) == exclude_id:
                    continue
                if tuple(_encode(_get_path(other, k)) for k in keys) == candidate:
                    raise RuntimeError(f"E11000 duplicate key error for collection {self.name}")

    def insert_one(self, document: dict[str, Any], *args, **kwargs) -> InsertOneResult:
        doc = copy.deepcopy(document)
        if "_id" not in doc or doc.get("_id") is None:
            doc["_id"] = ObjectId()
        self._check_unique(doc)
        self._upsert(doc)
        return InsertOneResult(doc["_id"])

    def insert_many(self, documents: Iterable[dict[str, Any]], *args, **kwargs) -> InsertManyResult:
        ids = []
        for document in documents:
            ids.append(self.insert_one(document).inserted_id)
        return InsertManyResult(ids)

    def find_one(self, filter: dict[str, Any] | None = None, *args, **kwargs) -> dict[str, Any] | None:
        sort = kwargs.get("sort")
        skip = int(kwargs.get("skip", 0) or 0)
        limit = kwargs.get("limit", 1)
        projection = kwargs.get("projection")
        docs = [d for d in self._all_docs() if _match(d, filter)]
        if sort:
            docs = SqlCursor(docs).sort(sort).to_list()
        docs = docs[skip:]
        if limit is not None:
            docs = docs[: int(limit)]
        if not docs:
            return None
        doc = copy.deepcopy(docs[0])
        return self._project(doc, projection)

    def find(self, filter: dict[str, Any] | None = None, *args, **kwargs) -> SqlCursor:
        projection = kwargs.get("projection")
        docs = [d for d in self._all_docs() if _match(d, filter)]
        cursor = SqlCursor(docs)
        if kwargs.get("sort"):
            cursor.sort(kwargs["sort"])
        if kwargs.get("skip") is not None:
            cursor.skip(kwargs["skip"])
        if kwargs.get("limit") is not None:
            cursor.limit(kwargs["limit"])
        if projection:
            cursor._docs = [self._project(d, projection) for d in cursor._docs]
        return cursor

    def _project(self, doc: dict[str, Any], projection: Any) -> dict[str, Any]:
        if not projection or projection is True:
            return doc
        if projection is False:
            return {}
        include = {k for k, v in projection.items() if v} if isinstance(projection, dict) else set()
        exclude = {k for k, v in projection.items() if not v} if isinstance(projection, dict) else set()
        if include and not exclude:
            out = {"_id": doc.get("_id")} if "_id" not in exclude else {}
            for key in include:
                if "." in key:
                    continue
                if key in doc:
                    out[key] = copy.deepcopy(doc[key])
            return out
        return {k: copy.deepcopy(v) for k, v in doc.items() if k not in exclude}

    def count_documents(self, filter: dict[str, Any] | None = None, **kwargs) -> int:
        return len([d for d in self._all_docs() if _match(d, filter)])

    def estimated_document_count(self, **kwargs) -> int:
        return len(self._all_docs())

    def distinct(self, key: str, filter: dict[str, Any] | None = None, **kwargs) -> list[Any]:
        vals = []
        seen = set()
        for doc in self._all_docs():
            if not _match(doc, filter):
                continue
            value = _get_path(doc, key)
            marker = _dump({"v": value}) if isinstance(value, (dict, list)) else repr(value)
            if marker not in seen:
                seen.add(marker)
                vals.append(copy.deepcopy(value))
        return vals

    def _matching_docs(self, filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [d for d in self._all_docs() if _match(d, filter)]

    def update_one(self, filter: dict[str, Any], update: dict[str, Any], upsert: bool = False, **kwargs) -> UpdateResult:
        docs = self._matching_docs(filter)
        if docs:
            new_doc, changed, _ = _apply_update(docs[0], update, upsert=False)
            if "_id" in docs[0]:
                new_doc["_id"] = docs[0]["_id"]
            self._check_unique(new_doc, exclude_id=self._doc_id(docs[0]))
            self._upsert(new_doc)
            return UpdateResult(matched_count=1, modified_count=1 if changed else 0, upserted_id=None, acknowledged=True)
        if upsert:
            seed = copy.deepcopy(filter or {})
            for k, v in seed.items():
                if not str(k).startswith("$") and "." not in k:
                    seed.setdefault(k, v)
            seed.setdefault("_id", ObjectId())
            new_doc, _, _ = _apply_update(seed, update, upsert=True, is_insert=True)
            new_doc.setdefault("_id", seed["_id"])
            self._check_unique(new_doc)
            self._upsert(new_doc)
            return UpdateResult(matched_count=0, modified_count=0, upserted_id=new_doc.get("_id"), acknowledged=True)
        return UpdateResult(matched_count=0, modified_count=0, upserted_id=None, acknowledged=True)

    def update_many(self, filter: dict[str, Any], update: dict[str, Any], upsert: bool = False, **kwargs) -> UpdateResult:
        docs = self._matching_docs(filter)
        modified = 0
        for doc in docs:
            new_doc, changed, _ = _apply_update(doc, update, upsert=False)
            if "_id" in doc:
                new_doc["_id"] = doc["_id"]
            self._check_unique(new_doc, exclude_id=self._doc_id(doc))
            self._upsert(new_doc)
            modified += int(changed)
        if upsert and not docs:
            return self.update_one(filter, update, upsert=True)
        return UpdateResult(matched_count=len(docs), modified_count=modified, upserted_id=None, acknowledged=True)

    def replace_one(self, filter: dict[str, Any], replacement: dict[str, Any], upsert: bool = False, **kwargs) -> UpdateResult:
        docs = self._matching_docs(filter)
        if docs:
            new_doc = copy.deepcopy(replacement)
            new_doc["_id"] = docs[0].get("_id", new_doc.get("_id", ObjectId()))
            self._check_unique(new_doc, exclude_id=self._doc_id(docs[0]))
            self._upsert(new_doc)
            return UpdateResult(matched_count=1, modified_count=1, upserted_id=None, acknowledged=True)
        if upsert:
            new_doc = copy.deepcopy(replacement)
            new_doc.setdefault("_id", ObjectId())
            self._check_unique(new_doc)
            self._upsert(new_doc)
            return UpdateResult(matched_count=0, modified_count=0, upserted_id=new_doc["_id"], acknowledged=True)
        return UpdateResult(matched_count=0, modified_count=0, upserted_id=None, acknowledged=True)

    def find_one_and_update(self, filter: dict[str, Any], update: dict[str, Any], return_document: Any = False, upsert: bool = False, **kwargs) -> dict[str, Any] | None:
        before = self.find_one(filter)
        self.update_one(filter, update, upsert=upsert)
        if return_document is True or (hasattr(return_document, "value") and str(return_document).endswith("AFTER")):
            return self.find_one(filter)
        return before

    def find_one_and_replace(self, filter: dict[str, Any], replacement: dict[str, Any], return_document: Any = False, upsert: bool = False, **kwargs) -> dict[str, Any] | None:
        before = self.find_one(filter)
        self.replace_one(filter, replacement, upsert=upsert)
        if return_document is True:
            return self.find_one(filter)
        return before

    def find_one_and_delete(self, filter: dict[str, Any], **kwargs) -> dict[str, Any] | None:
        before = self.find_one(filter)
        if before is not None:
            self.delete_one({"_id": before.get("_id")})
        return before

    def delete_one(self, filter: dict[str, Any], **kwargs) -> DeleteResult:
        docs = self._matching_docs(filter)
        if docs:
            self._delete_id(self._doc_id(docs[0]))
            return DeleteResult(deleted_count=1, acknowledged=True)
        return DeleteResult(deleted_count=0, acknowledged=True)

    def delete_many(self, filter: dict[str, Any] | None = None, **kwargs) -> DeleteResult:
        docs = self._matching_docs(filter)
        for doc in docs:
            self._delete_id(self._doc_id(doc))
        return DeleteResult(deleted_count=len(docs), acknowledged=True)

    def drop(self, **kwargs):
        self.delete_many({})
        return True

    def create_index(self, keys: Any, unique: bool = False, **kwargs):
        if isinstance(keys, str):
            key_list = [keys]
        elif isinstance(keys, dict):
            key_list = list(keys.keys())
        else:
            key_list = [item[0] if isinstance(item, (list, tuple)) else item for item in keys]
        name = "idx_" + "_".join(str(k).replace(".", "_").replace("$", "") for k in key_list) + ("_unique" if unique else "")
        self._indexes[name] = {"keys": key_list, "unique": unique, "spec": keys}
        return name

    def drop_index(self, name: str, **kwargs):
        self._indexes.pop(name, None)
        return True

    def index_information(self, **kwargs):
        info = {"_id_": {"key": [("_id", 1)], "unique": True}}
        for name, spec in self._indexes.items():
            info[name] = {"key": [(k, 1) for k in spec["keys"]], "unique": spec["unique"]}
        return info

    def list_indexes(self, **kwargs):
        return [{"name": name, "key": [(k, 1) for k in spec["keys"]], "unique": spec["unique"]} for name, spec in self._indexes.items()]

    def aggregate(self, pipeline: list[dict[str, Any]] | None = None, **kwargs) -> SqlCursor:
        docs = self._all_docs()
        for stage in pipeline or []:
            if not isinstance(stage, dict) or len(stage) != 1:
                continue
            op, spec = next(iter(stage.items()))
            if op == "$match":
                docs = [d for d in docs if _match(d, spec)]
            elif op == "$sort":
                docs = SqlCursor(docs).sort(spec).to_list()
            elif op == "$limit":
                docs = docs[: int(spec)]
            elif op == "$skip":
                docs = docs[int(spec):]
            elif op in {"$project", "$unset"}:
                if op == "$unset":
                    fields = spec if isinstance(spec, list) else ([spec] if isinstance(spec, str) else list(spec.keys()))
                    for doc in docs:
                        for field in fields:
                            _unset_path(doc, str(field))
                else:
                    docs = [self._project(d, spec) for d in docs]
            elif op in {"$addFields", "$set"}:
                for doc in docs:
                    for path, expr in (spec or {}).items():
                        _set_path(doc, path, _eval_expr(expr, doc))
            elif op == "$group":
                docs = self._group_docs(docs, spec or {})
            elif op == "$unwind":
                path = spec.get("path") if isinstance(spec, dict) else spec
                preserve = bool(spec.get("preserveNullAndEmptyArrays")) if isinstance(spec, dict) else False
                out = []
                for doc in docs:
                    arr = _get_path(doc, str(path).lstrip("$"))
                    if isinstance(arr, list) and arr:
                        for item in arr:
                            nd = copy.deepcopy(doc)
                            _set_path(nd, str(path).lstrip("$"), item)
                            out.append(nd)
                    elif preserve:
                        out.append(doc)
                docs = out
            elif op == "$count":
                docs = [{spec: len(docs)}]
            elif op in {"$replaceRoot", "$replaceWith"}:
                expr = spec.get("newRoot") if op == "$replaceRoot" and isinstance(spec, dict) else spec
                docs = [_eval_expr(expr, d) for d in docs if isinstance(_eval_expr(expr, d), dict)]
        return SqlCursor(docs)

    def _group_docs(self, docs: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
        id_expr = spec.get("_id")
        accum = {k: v for k, v in spec.items() if k != "_id"}
        groups: "OrderedDict[Any, dict[str, Any]]" = OrderedDict()
        for doc in docs:
            key = _eval_expr(id_expr, doc) if not (isinstance(id_expr, str) and id_expr.startswith("$")) else _get_path(doc, id_expr[1:])
            marker = _dump({"k": key})
            if marker not in groups:
                groups[marker] = {"_id": copy.deepcopy(key), "_docs": []}
            groups[marker]["_docs"].append(doc)
        out = []
        for group in groups.values():
            row = {"_id": group["_id"]}
            members = group["_docs"]
            for field, acc in accum.items():
                if not isinstance(acc, dict) or len(acc) != 1:
                    row[field] = acc
                    continue
                op, arg = next(iter(acc.items()))
                vals = [_eval_expr(arg, d) for d in members]
                if op == "$sum":
                    row[field] = sum((float(v) for v in vals if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)), 0)
                elif op == "$avg":
                    nums = [float(v) for v in vals if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)]
                    row[field] = sum(nums) / len(nums) if nums else None
                elif op == "$min":
                    row[field] = min(vals, key=_comparable, default=None)
                elif op == "$max":
                    row[field] = max(vals, key=_comparable, default=None)
                elif op == "$first":
                    row[field] = vals[0] if vals else None
                elif op == "$last":
                    row[field] = vals[-1] if vals else None
                elif op == "$push":
                    row[field] = copy.deepcopy(vals)
                elif op == "$addToSet":
                    seen = set(); arr = []
                    for v in vals:
                        m = _dump({"v": v})
                        if m not in seen:
                            seen.add(m); arr.append(copy.deepcopy(v))
                    row[field] = arr
                elif op == "$count":
                    row[field] = len(members)
                else:
                    row[field] = vals[0] if vals else None
            out.append(row)
        return out


class SqlDocumentDatabase:
    def __init__(self, store: "SqlDocumentStore", name: str | None = None):
        self.store = store
        self.name = name or "default"

    def get_collection(self, name: str) -> SqlDocumentCollection:
        return SqlDocumentCollection(self.store, name)

    def __getitem__(self, name: str) -> SqlDocumentCollection:
        return self.get_collection(name)

    def command(self, cmd: str = "ping", **kwargs):
        if cmd == "ping":
            with self.store.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return {"ok": 1}
        raise NotImplementedError(f"Unsupported database command: {cmd}")

    def list_collection_names(self, **kwargs):
        with self.store.engine.connect() as conn:
            rows = conn.execute(select(self.store.table.c.collection_name).distinct()).fetchall()
        return [r[0] for r in rows]


class SqlDocumentStore:
    def __init__(self, url: str, provider: str | None = None):
        self.url = normalize_sql_url(url, provider)
        connect_args = {"check_same_thread": False} if self.url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(self.url, pool_pre_ping=True, connect_args=connect_args)
        self.metadata = MetaData()
        self.table = Table(
            "ll_documents",
            self.metadata,
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("collection_name", String(200), nullable=False),
            Column("doc_id", String(200), nullable=False),
            Column("document", Text, nullable=False),
            Column("created_at", DateTime, nullable=False),
            Column("updated_at", DateTime, nullable=False),
            UniqueConstraint("collection_name", "doc_id", name="uq_ll_documents_collection_doc"),
        )
        self.metadata.create_all(self.engine)

    def __getitem__(self, name: str) -> SqlDocumentDatabase:
        return SqlDocumentDatabase(self, name)

    def database(self, name: str | None = None) -> SqlDocumentDatabase:
        return SqlDocumentDatabase(self, name)

    def ping(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def dispose(self):
        self.engine.dispose()


class AsyncSqlCursor(SqlCursor):
    def sort(self, key_or_list: Any, direction: Any = None) -> "AsyncSqlCursor":
        super().sort(key_or_list, direction)
        return self

    def limit(self, n: int) -> "AsyncSqlCursor":
        super().limit(n)
        return self

    def skip(self, n: int) -> "AsyncSqlCursor":
        super().skip(n)
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        return super().to_list(length)


class AsyncSqlDocumentCollection:
    def __init__(self, collection: SqlDocumentCollection):
        self._collection = collection
        self.name = collection.name

    def __getattr__(self, item):
        attr = getattr(self._collection, item)
        if callable(attr):
            async def call(*args, **kwargs):
                return await asyncio.to_thread(attr, *args, **kwargs)
            return call
        return attr

    def find(self, filter: dict[str, Any] | None = None, *args, **kwargs) -> AsyncSqlCursor:
        return AsyncSqlCursor(self._collection.find(filter, *args, **kwargs)._docs)

    def aggregate(self, pipeline: list[dict[str, Any]] | None = None, **kwargs) -> AsyncSqlCursor:
        return AsyncSqlCursor(self._collection.aggregate(pipeline, **kwargs)._docs)

    @property
    def raw(self):
        return self._collection


class AsyncSqlDocumentDatabase:
    def __init__(self, store: SqlDocumentStore, name: str | None = None):
        self.store = store
        self.name = name or "default"

    def get_collection(self, name: str) -> AsyncSqlDocumentCollection:
        return AsyncSqlDocumentCollection(SqlDocumentCollection(self.store, name))

    def __getitem__(self, name: str) -> AsyncSqlDocumentCollection:
        return self.get_collection(name)

    async def command(self, cmd: str = "ping", **kwargs):
        return await asyncio.to_thread(self.store.database(self.name).command, cmd, **kwargs)

    async def list_collection_names(self, **kwargs):
        return await asyncio.to_thread(self.store.database(self.name).list_collection_names, **kwargs)


class AsyncSqlDocumentStore:
    def __init__(self, url: str, provider: str | None = None):
        self._store = SqlDocumentStore(url, provider)

    def __getitem__(self, name: str) -> AsyncSqlDocumentDatabase:
        return AsyncSqlDocumentDatabase(self._store, name)

    def database(self, name: str | None = None) -> AsyncSqlDocumentDatabase:
        return AsyncSqlDocumentDatabase(self._store, name)

    async def ping(self) -> bool:
        return await asyncio.to_thread(self._store.ping)

    async def dispose(self):
        await asyncio.to_thread(self._store.dispose)
