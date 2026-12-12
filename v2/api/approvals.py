"""DM approvals API — see docs/APPROVALS_API.md."""
from functools import wraps

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from ..core import approvals as ap

approvals_bp = Blueprint("approvals", __name__, url_prefix="/api/approvals")
notifications_bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")
trash_bp = Blueprint("trash", __name__, url_prefix="/api/trash")


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def signed_in(view):
    """JWT + an active user; ApprovalError -> its JSON body + status."""
    @jwt_required()
    @wraps(view)
    def wrapper(*args, **kwargs):
        person = ap.current_person()
        if person is None:
            return jsonify({"status": "error", "code": "SIGNED_OUT", "message": "Please sign in again."}), 401
        try:
            return view(person, *args, **kwargs)
        except ap.ApprovalError as e:
            return jsonify(e.body()), e.status
    return wrapper


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@approvals_bp.route("/rules", methods=["GET"])
@signed_in
def rules(person):
    return jsonify(ap.rules_for(person))


@approvals_bp.route("/access", methods=["GET"])
@signed_in
def access(person):
    rid = _int(request.args.get("record_id"))
    if not rid:
        raise ap.ApprovalError(400, "BAD_ID", "Which entry?")
    return jsonify(ap.access(person, request.args.get("record_type", ""), rid))


@approvals_bp.route("/unlock", methods=["POST"])
@signed_in
def create_unlock(person):
    b = _body()
    return jsonify(ap.create_unlock(person, b.get("record_type", ""), _int(b.get("record_id"), 0), b.get("reason"))), 201


@approvals_bp.route("/delete", methods=["POST"])
@signed_in
def create_delete(person):
    b = _body()
    return jsonify(ap.create_delete(person, b.get("record_type", ""), _int(b.get("record_id"), 0), b.get("reason_code"),
                                    b.get("reason"), b.get("original_type"), _int(b.get("original_id")))), 201


@approvals_bp.route("/entry", methods=["POST"])
@signed_in
def create_entry(person):
    b = _body()
    return jsonify(ap.create_entry(person, b.get("record_type", ""), b.get("payload"))), 201


@approvals_bp.route("/original-candidates", methods=["GET"])
@signed_in
def original_candidates(person):
    return jsonify(ap.original_candidates(person, request.args.get("record_type", ""),
                                          _int(request.args.get("record_id"), 0), request.args.get("q")))


@approvals_bp.route("", methods=["GET"])
@approvals_bp.route("/", methods=["GET"])
@signed_in
def list_requests(person):
    a = request.args
    return jsonify(ap.list_requests(person, status=a.get("status", "pending"), kind=a.get("kind"),
                                    mine=a.get("mine") in ("1", "true"), q=a.get("q"),
                                    page=_int(a.get("page"), 1), per_page=_int(a.get("per_page"), 30)))


@approvals_bp.route("/counts", methods=["GET"])
@signed_in
def counts(person):
    return jsonify(ap.counts(person))


@approvals_bp.route("/unlocked", methods=["GET"])
@signed_in
def unlocked(person):
    return jsonify(ap.open_unlocks_for(person))


@approvals_bp.route("/settings", methods=["GET"])
@signed_in
def get_settings(person):
    if not (person.can_approve or person.role == "admin"):
        raise ap.ApprovalError(403, "FORBIDDEN", "Only Rajesh, Dhruv, Priyanka or an admin can see these settings.")
    with ap.tx() as cur:
        return jsonify(ap.settings(cur))


@approvals_bp.route("/settings", methods=["PUT"])
@signed_in
def put_settings(person):
    return jsonify(ap.save_settings(person, _body()))


@approvals_bp.route("/bulk", methods=["POST"])
@signed_in
def bulk(person):
    b = _body()
    return jsonify(ap.bulk(person, b.get("action"), b.get("ids") or [], b.get("note")))


@approvals_bp.route("/<int:request_id>", methods=["GET"])
@signed_in
def get_request(person, request_id):
    return jsonify(ap.get_request(person, request_id))


@approvals_bp.route("/<int:request_id>/approve", methods=["POST"])
@signed_in
def approve(person, request_id):
    b = _body()
    return jsonify(ap.decide(person, request_id, "approve", b.get("note"), b.get("confirm_risks") or []))


@approvals_bp.route("/<int:request_id>/reject", methods=["POST"])
@signed_in
def reject(person, request_id):
    return jsonify(ap.decide(person, request_id, "reject", _body().get("note")))


@approvals_bp.route("/<int:request_id>/withdraw", methods=["POST"])
@signed_in
def withdraw(person, request_id):
    return jsonify(ap.withdraw(person, request_id))


@approvals_bp.route("/<int:request_id>/notes", methods=["GET"])
@signed_in
def list_notes(person, request_id):
    return jsonify(ap.list_notes(person, request_id))


@approvals_bp.route("/<int:request_id>/notes", methods=["POST"])
@signed_in
def add_note(person, request_id):
    return jsonify(ap.add_note(person, request_id, _body().get("body"))), 201


@approvals_bp.route("/notes/<int:note_id>", methods=["PATCH"])
@signed_in
def edit_note(person, note_id):
    return jsonify(ap.edit_note(person, note_id, _body().get("body")))


@approvals_bp.route("/notes/<int:note_id>", methods=["DELETE"])
@signed_in
def delete_note(person, note_id):
    ap.delete_note(person, note_id)
    return jsonify({"status": "okay"})


@notifications_bp.route("", methods=["GET"])
@notifications_bp.route("/", methods=["GET"])
@signed_in
def my_notifications(person):
    return jsonify(ap.my_notifications(person))


@notifications_bp.route("/read", methods=["POST"])
@signed_in
def mark_read(person):
    b = _body()
    return jsonify(ap.mark_read(person, b.get("ids"), bool(b.get("all"))))


@trash_bp.route("", methods=["GET"])
@trash_bp.route("/", methods=["GET"])
@signed_in
def list_trash(person):
    a = request.args
    return jsonify(ap.list_trash(person, a.get("q"), a.get("record_type"), _int(a.get("page"), 1)))


@trash_bp.route("/<int:trash_id>", methods=["GET"])
@signed_in
def get_trash(person, trash_id):
    return jsonify(ap.get_trash(person, trash_id))
