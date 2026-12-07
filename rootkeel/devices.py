# SPDX-License-Identifier: AGPL-3.0-only
"""Device sign-in: rt login on a computer without copying the owner credential to it.

After the OAuth 2.0 device authorization grant (RFC 8628). rt login asks the broker for a device code, which rt keeps,
and a short user code, which the person approves from a computer where rt is already signed in (rt device approve
CODE) or on the server (python3 -m rootkeel.admin device-approve CODE). rt's next poll then receives a new random
credential for that computer, once. The broker keeps only hashes of both codes and of the credential.

A device credential works wherever the owner credential does, for the owner who approved it, until the device is
revoked: then it is refused, and the session grants it issued end. Rotating the owner credential leaves devices
signed in; revoke them too to end every sign-in.

The broker and the admin CLI share these functions; they take the store and raise Refused with an HTTP status.
"""
import secrets
import sqlite3
import time

from .store import digest

# Device credentials start with this, so the broker tells them from the owner credential, and secret scanners find them.
PREFIX = "rkd_"
# RFC 8628 section 6.1: eight characters from 20 consonants (no vowels, so no words), shown as XXXX-XXXX.
ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
CODE_LENGTH = 8
REQUEST_SECONDS = 600
INTERVAL = 5
# A poll that comes after approval but just past the code's expiry still receives its credential.
GRACE = 60
# Sign-ins one client address may have waiting for approval, and all clients together.
CLIENT_PENDING = 5
MAX_PENDING = 256
MAX_NAME = 64


class Refused(Exception):
    """A request the device flow refuses: an HTTP status and words for the person."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


class Pending(Refused):
    """A poll that receives no credential (yet): RFC 8628 section 3.5's error code and a description."""

    def __init__(self, error, description):
        super().__init__(400, description)
        self.error = error


REFUSALS = {
    "unknown": (404, "No sign-in is waiting with this code. Check the code rt login shows, or run rt login again."),
    "expired": (410, f"This code has expired: it works for {REQUEST_SECONDS // 60} minutes. Run rt login again."),
    "used": (409, "This code was already used. Run rt login again for a new code."),
    "other-owner": (403, "Another owner is approving this code. Run rt login again."),
}


def user_code(value):
    """The canonical user code (upper case, no separators), or None when it cannot be one."""
    if not isinstance(value, str) or len(value) > 32:
        return None
    code = "".join(c for c in value.upper() if c not in " -")
    return code if len(code) == CODE_LENGTH and all(c in ALPHABET for c in code) else None


def shown(code):
    return code[:4] + "-" + code[4:]


def device_name(value):
    """A name the person recognises the computer by: printable, 1..64 characters, spaces collapsed."""
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 0 < len(name) <= MAX_NAME and name.isprintable() else None


def start(store, name, client):
    """A new sign-in request from this client (a digest of its address): the codes rt shows and polls with."""
    now, pending = time.time(), "used IS NULL AND denied IS NULL AND expires>?"
    if store.one("SELECT COUNT(*) AS n FROM device_requests WHERE client=? AND " + pending, (client, now))["n"] >= CLIENT_PENDING:
        raise Refused(429, f"Too many sign-ins from your address are waiting for approval; approve them or wait "
                           f"{REQUEST_SECONDS // 60} minutes")
    if store.one("SELECT COUNT(*) AS n FROM device_requests WHERE " + pending, (now,))["n"] >= MAX_PENDING:
        raise Refused(429, "Too many sign-ins are waiting for approval; try again in a few minutes")
    device = secrets.token_urlsafe(32)
    for _ in range(8):
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        try:
            store.execute("INSERT INTO device_requests(hash,user_hash,name,client,requested,expires) VALUES(?,?,?,?,?,?)",
                          (digest(device), digest(code), name, client, now, now + REQUEST_SECONDS))
            break
        except sqlite3.IntegrityError:
            continue  # The user code of another request, within the last day.
    else:
        raise Refused(503, "No free sign-in code; try again")
    return {"device_code": device, "user_code": shown(code), "expires_in": REQUEST_SECONDS, "interval": INTERVAL}


def poll(store, device_code):
    """rt's poll: (credential, device row) once the request is approved; else Pending, with RFC 8628's error code."""
    row = store.one("SELECT * FROM device_requests WHERE hash=?", (digest(device_code),)) if isinstance(device_code, str) else None
    if not row:
        raise Pending("invalid_grant", "Unknown code; run rt login again.")
    now = time.time()
    store.execute("UPDATE device_requests SET polled=? WHERE hash=?", (now, row["hash"]))
    if row["used"]:
        raise Pending("invalid_grant", "This code was already used; run rt login again.")
    if row["denied"]:
        raise Pending("access_denied", "The sign-in was denied.")
    if row["expires"] + (GRACE if row["approved"] else 0) <= now:
        raise Pending("expired_token", f"The code expired after {REQUEST_SECONDS // 60} minutes; run rt login again.")
    if row["polled"] and now - row["polled"] < INTERVAL - 0.5:
        raise Pending("slow_down", f"Poll at most every {INTERVAL} seconds.")
    if not row["approved"]:
        raise Pending("authorization_pending", "Waiting for approval.")
    # Single use: only the first poll after approval receives the credential.
    if store.execute("UPDATE device_requests SET used=? WHERE hash=? AND used IS NULL", (now, row["hash"])).rowcount != 1:
        raise Pending("invalid_grant", "This code was already used; run rt login again.")
    device, credential = "d_" + secrets.token_hex(12), PREFIX + secrets.token_urlsafe(32)
    with store.db:
        store.db.execute("INSERT INTO devices(id,hash,owner,name,created) VALUES(?,?,?,?,?)",
                         (device, digest(credential), row["owner"], row["name"], now))
        store.db.execute("UPDATE device_requests SET device=? WHERE hash=?", (device, row["hash"]))
    store.audit("device-login", actor="device", owner=row["owner"], device=device)
    return credential, store.one("SELECT * FROM devices WHERE id=?", (device,))


def claim(store, owner, code):
    """The waiting request this user code names, held for this owner from now on; refused with a reason otherwise."""
    code, now = user_code(code), time.time()
    row = store.one("SELECT * FROM device_requests WHERE user_hash=?", (digest(code),)) if code else None
    reason = ("unknown" if not row else "used" if row["approved"] or row["denied"] or row["used"] else
              "expired" if row["expires"] <= now else "other-owner" if row["owner"] not in (None, owner) else None)
    # The first owner to look a code up holds it: no other owner can approve it afterwards.
    if not reason and store.execute("UPDATE device_requests SET owner=? WHERE hash=? AND (owner IS NULL OR owner=?)",
                                    (owner, row["hash"], owner)).rowcount != 1:
        reason = "other-owner"
    if reason:
        raise Refused(*REFUSALS[reason])
    return row


def approve(store, owner, code, actor="owner"):
    """Approve the waiting request: rt's next poll receives a credential for this owner."""
    row = claim(store, owner, code)
    if store.execute("UPDATE device_requests SET approved=? WHERE hash=? AND owner=? AND approved IS NULL "
                     "AND denied IS NULL AND used IS NULL AND expires>?",
                     (time.time(), row["hash"], owner, time.time())).rowcount != 1:
        raise Refused(*REFUSALS["used"])
    store.audit("device-approved", actor=actor, owner=owner)
    return row


def deny(store, owner, code, actor="owner"):
    row = claim(store, owner, code)
    store.execute("UPDATE device_requests SET denied=? WHERE hash=?", (time.time(), row["hash"]))
    store.audit("device-denied", actor=actor, owner=owner)
    return row


def summary(row):
    """What the person approving sees of a request."""
    return {"name": row["name"], "requested": row["requested"], "expires": row["expires"]}


def credential_device(store, presented):
    """The live device this credential belongs to, or None when it is not a device credential (or not one this broker
    issued). A revoked device's credential is refused."""
    if not isinstance(presented, str) or not presented.startswith(PREFIX):
        return None
    row = store.one("SELECT * FROM devices WHERE hash=?", (digest(presented),))
    if not row:
        return None
    if row["revoked"]:
        store.audit("device-refused", actor="device", owner=row["owner"], device=row["id"], outcome="denied")
        raise Refused(401, "This computer was signed out (its device was revoked); run rt login again")
    store.execute("UPDATE devices SET last_used=? WHERE id=?", (time.time(), row["id"]))
    return row


def listing(store, owner=None):
    """Signed-in devices, newest first: the owner's, or with owner None every owner's."""
    where, params = ("WHERE revoked IS NULL AND owner=?", (owner,)) if owner is not None else ("WHERE revoked IS NULL", ())
    return [dict(row) for row in store.all(f"SELECT id,owner,name,created,last_used FROM devices {where} "
                                           "ORDER BY created DESC", params)]


def revoke(store, device, actor="owner"):
    """Refuse the device's credential from now on. Returns the ids of the open grants it issued, for the caller to
    end; None when there is no such device."""
    row = store.one("SELECT * FROM devices WHERE id=?", (device,))
    if not row:
        return None
    if not row["revoked"]:
        store.execute("UPDATE devices SET revoked=? WHERE id=?", (time.time(), device))
        store.audit("device-revoked", actor=actor, owner=row["owner"], device=device)
    return [ref["id"] for ref in store.all("SELECT id FROM grants WHERE device=? AND revoked IS NULL", (device,))]
