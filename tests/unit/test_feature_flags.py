"""Environment-based module switches (FMS_INCIDENT_MODULE_ENABLED,
FMS_VEHICLE_QR_ENABLED).

Deliberately NOT System Parameters: whether a module exists on a
deployment is an operator decision made in .env and applied by a
restart, not a business rule an administrator flips at runtime.
"""
import pytest
from flask import jsonify

from app.core import feature_flags as ff


# ── Parsing ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", ["true", "TRUE", " True ", "1", "yes", "on"])
def test_truthy_values_enable(raw):
    assert ff.parse_bool(raw, default=False) is True


@pytest.mark.parametrize("raw", ["false", "FALSE", "0", "no", "off", " Off "])
def test_falsy_values_disable(raw):
    assert ff.parse_bool(raw, default=True) is False


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_missing_or_blank_takes_the_default(raw):
    assert ff.parse_bool(raw, default=False) is False
    assert ff.parse_bool(raw, default=True) is True


def test_unrecognised_value_takes_the_default_not_a_guess():
    # "ture" must not switch a module ON by accident, and must not
    # switch an ON-by-default one OFF either.
    assert ff.parse_bool("ture", default=False) is False
    assert ff.parse_bool("ture", default=True) is True


def test_optional_modules_are_off_when_the_variables_are_missing():
    flags = ff.load_features(env={})
    assert flags == {"incident": False, "vehicle_qr": False,
                     "force_track": False}


def test_each_flag_reads_its_own_variable():
    flags = ff.load_features(env={"FMS_INCIDENT_MODULE_ENABLED": "true"})
    assert flags == {"incident": True, "vehicle_qr": False,
                     "force_track": False}
    flags = ff.load_features(env={"FMS_VEHICLE_QR_ENABLED": "1"})
    assert flags == {"incident": False, "vehicle_qr": True,
                     "force_track": False}
    flags = ff.load_features(env={"FMS_FORCE_TRACK_ENABLED": "yes"})
    assert flags == {"incident": False, "vehicle_qr": False,
                     "force_track": True}


# ── Runtime checks ──────────────────────────────────────────────────

def test_is_enabled_reads_the_app_config(app):
    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False}
    assert ff.is_enabled("incident") is True
    assert ff.is_enabled("vehicle_qr") is False


def test_unknown_feature_name_is_a_programming_error(app):
    # A typo must fail loudly, never silently read as "disabled".
    with pytest.raises(KeyError):
        ff.is_enabled("incidents")


def test_missing_config_key_means_disabled(app):
    app.config.pop("FMS_FEATURES", None)
    assert ff.is_enabled("incident") is False


def test_disabled_response_shape(app):
    with app.test_request_context():
        body, status = ff.feature_disabled_response("incident")
        payload = body.get_json()
    assert status == 404
    assert payload["error"] == "feature_disabled"
    assert payload["code"] == "FEATURE_DISABLED"
    assert payload["feature"] == "incident"
    assert "not enabled" in payload["message"]


def test_feature_required_decorator(app):
    @ff.feature_required("vehicle_qr")
    def view():
        return jsonify({"ok": True})

    with app.test_request_context():
        app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": True}
        assert view().get_json() == {"ok": True}
        app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False}
        body, status = view()
        assert status == 404
        assert body.get_json()["feature"] == "vehicle_qr"


# ── The /api/v1 safety net (prefix guard) ───────────────────────────

def test_api_guard_blocks_a_disabled_modules_prefix(app, client):
    app.config["FMS_FEATURES"] = {"incident": False, "vehicle_qr": False}
    # No endpoint is needed behind the prefix: the guard answers first,
    # so an endpoint someone forgets to decorate is still covered.
    for path in ("/api/v1/incidents", "/api/v1/incidents/5/status",
                 "/api/v1/vehicle-qr/labels"):
        resp = client.get(path)
        assert resp.status_code == 404, path
        assert resp.get_json()["code"] == "FEATURE_DISABLED", path


def test_api_guard_leaves_other_modules_alone(app, client):
    app.config["FMS_FEATURES"] = {"incident": False, "vehicle_qr": False}
    # Unauthenticated -> the normal 401, proving the guard didn't
    # intercept a path that merely shares a word with a feature.
    resp = client.get("/api/v1/vehicles")
    assert resp.status_code == 401
    resp = client.get("/api/v1/me")
    assert resp.status_code == 401


def test_api_guard_does_not_match_partial_segments(app, client):
    app.config["FMS_FEATURES"] = {"incident": False, "vehicle_qr": False}
    # "/incidents-report" is not under "/incidents".
    resp = client.get("/api/v1/incidents-report")
    assert resp.status_code == 404
    assert (resp.get_json() or {}).get("code") != "FEATURE_DISABLED"


def test_testing_config_enables_every_optional_module(app):
    # The rest of the suite exercises the modules as enabled; the
    # disabled path is covered explicitly by tests that flip the flag.
    assert app.config["FMS_FEATURES"] == {"incident": True,
                                          "vehicle_qr": True,
                                          "force_track": True}


# ── GET /api/v1/me carries the switches ─────────────────────────────

def _token_for_plain_user(db, client):
    from app.core.security.password import hash_password
    from app.modules.user_management.models import User
    u = User(username="ffuser", email="ff@e.com", is_active=True,
             password_hash=hash_password("secret123"))
    db.session.add(u)
    db.session.commit()
    r = client.post("/api/v1/auth/token",
                    json={"username": "ffuser", "password": "secret123"})
    return {"Authorization": f"Bearer {r.get_json()['access_token']}"}


def test_me_reports_the_switches(app, db, client):
    hdr = _token_for_plain_user(db, client)
    app.config["FMS_FEATURES"] = {"incident": True, "vehicle_qr": False,
                                  "force_track": True}
    body = client.get("/api/v1/me", headers=hdr).get_json()
    assert body["features"] == {"incident": True, "vehicle_qr": False,
                                "force_track": True}
    app.config["FMS_FEATURES"] = {"incident": False, "vehicle_qr": True}
    body = client.get("/api/v1/me", headers=hdr).get_json()
    # A flag missing from the config reads as off, never as on.
    assert body["features"] == {"incident": False, "vehicle_qr": True,
                                "force_track": False}


def test_me_features_are_plain_booleans_only(app, db, client):
    # Nothing about env var names, labels or prefixes leaks to clients.
    hdr = _token_for_plain_user(db, client)
    body = client.get("/api/v1/me", headers=hdr).get_json()
    assert set(body["features"]) == {"incident", "vehicle_qr",
                                     "force_track"}
    assert all(isinstance(v, bool) for v in body["features"].values())
