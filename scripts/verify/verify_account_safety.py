#!/usr/bin/env python3
"""Verify that one account can't get at another's details or files.

Signs people up, in and out against a throwaway SQLite database and upload folder, with the network off:
both sign-up routes with a user ID that is taken, the list of accounts, profile pictures, user IDs that mean
something in a path, and what signing in writes to the log.

Usage:  python scripts/verify/verify_account_safety.py        (from the repo root)
Exit:   0 all checks passed, 1 otherwise.
"""
import base64, contextlib, io, logging, os, secrets, socket, sys, tempfile, warnings

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.chdir(REPO)
sys.path.insert(0, REPO)
os.environ.setdefault("SECRET_KEY", "verify-account-safety")
warnings.filterwarnings("ignore")
PASSWORD = "Aa1!" + secrets.token_urlsafe(16)
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
SECRETS = {"email": "zzmail@example.invalid", "student ID": "zzsid4711"}
_failures = []


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label + (f"   [{detail}]" if detail and not cond else ""))
    if not cond:
        _failures.append(label)


def no_network(*_args, **_kwargs):
    raise OSError("the network is off in this check")


def main():
    import __init__ as pkg
    from sqlalchemy import create_engine
    app, db = pkg.app, pkg.db
    scratch = tempfile.mkdtemp(prefix="account-safety-")
    app.config["UPLOAD_FOLDER"] = os.path.join(scratch, "uploads")
    os.makedirs(app.config["UPLOAD_FOLDER"])
    with app.app_context():
        db.engines[None] = create_engine(f"sqlite:///{os.path.join(scratch, 'new.db')}")
    import main  # noqa: F401  registers every model and blueprint
    from model.user import User
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
    logging.disable(logging.CRITICAL)
    socket.socket.connect = socket.create_connection = socket.getaddrinfo = no_network

    with app.app_context():
        db.create_all()
        for uid, role in (("zz_student", "User"), ("zz_other", "User"), ("zz_teacher", "Teacher")):
            db.session.add(User(name=f"Name {uid}", uid=uid, password=PASSWORD, role=role))
        db.session.commit()
        for account in User.query.all():
            account.activate()
        User.query.filter_by(_uid="zz_other").first().update({"email": SECRETS["email"], "sid": SECRETS["student ID"]})

    def call(client, method, path, body=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return client.open(path, method=method, json=body)

    def signed_in(uid):
        client = app.test_client()
        assert call(client, "POST", "/api/authenticate", {"uid": uid, "password": PASSWORD}).status_code == 200, uid
        return client

    def shows(response):
        return [name for name, word in SECRETS.items() if word in response.get_data(as_text=True)]

    # A user ID that is taken
    taken = {"name": "Somebody Else", "uid": "zz_other", "password": PASSWORD}
    from unittest import mock
    with mock.patch("api.user.GitHubUser") as github:
        github.return_value.get.return_value = ({}, 200)
        for path in ("/api/user", "/api/user/guest"):
            r = call(app.test_client(), "POST", path, taken)
            check(f"POST {path} with a taken user ID: 409 and only a message", r.status_code == 409 and set(r.get_json()) == {"message"}, f"{r.status_code} {sorted(r.get_json())}")
        r = call(app.test_client(), "POST", "/api/user/guest", {"uid": "zz_new", "password": PASSWORD})
        check("a new guest can still sign up", r.status_code == 200 and r.get_json()["uid"] == "zz_new", r.status_code)
        for uid in ("../zz", "a/b", "..", "q?x", "h#x"):
            for path in ("/api/user", "/api/user/guest"):
                r = call(app.test_client(), "POST", path, {**taken, "uid": uid})
                check(f"POST {path} refuses the user ID {uid!r}", r.status_code >= 400, r.status_code)
        student = signed_in("zz_student")
        call(student, "PUT", "/api/user", {"uid": "../zz"})
    with app.app_context():
        check("no account got such a user ID", all("/" not in u.uid and u.uid != ".." for u in User.query.all()))
        db.session.remove()

    # The list of accounts
    r = call(student, "GET", "/api/user")
    check("a student's list of accounts has nobody else's email or student ID", r.status_code == 200 and not shows(r), shows(r))
    r = call(signed_in("zz_teacher"), "GET", "/api/user")
    check("a Teacher still sees them", r.status_code == 200 and len(shows(r)) == 2, shows(r))
    check("nobody signed out reads the list", call(app.test_client(), "GET", "/api/user").status_code == 401)

    # Profile pictures
    check("a student's own picture is saved and read", call(student, "PUT", "/api/id/pfp", {"pfp": PNG}).status_code == 200
          and call(student, "GET", "/api/id/pfp").status_code == 200)
    outside = os.path.join(scratch, "outside.txt")
    with open(outside, "w") as fh:
        fh.write("not a picture")
    for value in (outside, "../../outside.txt", "../outside.txt"):
        call(student, "PUT", "/api/user", {"pfp": value})
        r = call(student, "GET", "/api/id/pfp")
        said = (r.get_json(silent=True) or {}).get("pfp") or ""
        check("only a picture in the student's own folder can be read", b"not a picture" not in base64.b64decode(said), r.status_code)
        call(student, "DELETE", "/api/id/pfp")
    check("and only one there can be deleted", os.path.exists(outside))

    # The log
    log = io.StringIO()
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        r = app.test_client().post("/api/authenticate", json={"uid": "zz_teacher", "password": PASSWORD})
    cookie = next((h for h in r.headers.getlist("Set-Cookie") if h.startswith(app.config["JWT_TOKEN_NAME"] + "=")), "")
    token = cookie.partition("=")[2].split(";")[0]
    check("signing in works and writes no token to the log", token.count(".") == 2 and token not in log.getvalue())

    print(f"\n{'ALL PASSED' if not _failures else f'{len(_failures)} FAILED'}")
    sys.exit(1 if _failures else 0)


if __name__ == "__main__":
    main()
