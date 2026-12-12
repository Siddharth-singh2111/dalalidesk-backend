"""
Decorators that put the approval rules (v2/core/approvals.py) in front of DM's
existing save / delete routes. They run AFTER the route's own JWT + permission
checks (put them directly above the view function) and only restrict staff.
"""
from functools import wraps
from typing import Callable, Optional

from flask import jsonify, make_response, request

from . import approvals as ap


def _json() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _refused(e: "ap.ApprovalError"):
    return make_response(jsonify(e.body()), e.status)


def _went_well(resp) -> bool:
    if resp.status_code >= 400:
        return False
    body = resp.get_json(silent=True)
    if isinstance(body, dict) and (body.get("status") == "error" or body.get("error")):
        return False
    return True


def edit_guard(record_type: Callable[[dict], Optional[str]], record_id: Callable[[dict], Optional[int]],
               new_date: Optional[Callable[[dict], object]] = None, consume: bool = True):
    """Staff may edit for 2 days after entry; later only with an open unlock (used up by a good save)."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            rt = record_type(kwargs)
            unlock_id = None
            if rt in ap.RECORD_TYPES:
                rid = record_id(kwargs)
                if rid:
                    try:
                        unlock_id = ap.check_edit(ap.current_person(), rt, int(rid),
                                                  new_date(kwargs) if new_date else None)
                    except ap.ApprovalError as e:
                        return _refused(e)
            resp = make_response(view(*args, **kwargs))
            if consume and unlock_id and _went_well(resp):
                ap.use_unlock(unlock_id)
            return resp
        return wrapper
    return deco


def delete_guard(record_type: Callable[[dict], Optional[str]], record_id: Callable[[dict], Optional[int]]):
    """Staff may delete for 2 days after entry; later they must ask (Request deletion)."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            rt = record_type(kwargs)
            if rt in ap.RECORD_TYPES:
                rid = record_id(kwargs)
                if rid:
                    try:
                        ap.check_delete(ap.current_person(), rt, int(rid))
                    except ap.ApprovalError as e:
                        return _refused(e)
            return view(*args, **kwargs)
        return wrapper
    return deco


def create_guard(record_type: Callable[[dict], Optional[str]]):
    """Staff entries dated in a closed previous financial year go to approval instead."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            rt = record_type(kwargs)
            if rt in ap.RECORD_TYPES:
                try:
                    ap.check_create(ap.current_person(), rt, _json())
                except ap.ApprovalError as e:
                    return _refused(e)
            return view(*args, **kwargs)
        return wrapper
    return deco


# small getters
def fixed(rt: str):
    return lambda kw: rt


def from_kwarg(name: str):
    return lambda kw: kw.get(name)


def table_kwarg(kw):
    return kw.get("table_name")


def json_entity(kw):
    return _json().get("entity")


def json_id(kw):
    value = _json().get("id")
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def json_field(name: str):
    return lambda kw: _json().get(name)
