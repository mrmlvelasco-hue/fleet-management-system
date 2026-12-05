"""`flask templates reset` -- bringing an existing stored row up to a
changed built-in default (e.g. OATH_OF_UNDERTAKING's body becoming the
client's Appendix A), without clobbering a row a fleet manager has
since hand-edited in System Administration.

_seed_print_templates() only INSERTS a missing row and is deliberately
silent about an existing one -- this command is the explicit, opt-in
counterpart for the one case seeding will never handle: the built-in
text itself changed and an existing deployment needs to catch up.
"""
import pytest

from app.modules.system_admin.models import PrintTemplate
from app.modules.system_admin.services.print_template_service import (
    PRINT_TEMPLATE_DEFAULTS, PRINT_TEMPLATE_PREVIOUS_DEFAULTS)

CODE = "OATH_OF_UNDERTAKING"
CURRENT_BODY = PRINT_TEMPLATE_DEFAULTS[CODE][2]
CURRENT_NAME = PRINT_TEMPLATE_DEFAULTS[CODE][0]
# The most recent of possibly several prior bodies on record --
PREVIOUS_BODY = PRINT_TEMPLATE_PREVIOUS_DEFAULTS[CODE][-1]


@pytest.fixture()
def old_row(app, db):
    row = PrintTemplate(code=CODE, name="Oath of Undertaking",
                        description="x", body_html=PREVIOUS_BODY,
                        paper_size="A4")
    db.session.add(row)
    db.session.commit()
    return row


def _run(app, *args):
    return app.test_cli_runner().invoke(args=["templates", "reset", *args])


def test_dry_run_reports_without_writing(app, old_row):
    result = _run(app, CODE)
    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert PrintTemplate.query.get(old_row.id).body_html == PREVIOUS_BODY


def test_commit_applies_the_current_body_and_name(app, old_row):
    result = _run(app, CODE, "--commit")
    assert result.exit_code == 0
    assert "APPLIED" in result.output
    row = PrintTemplate.query.get(old_row.id)
    assert row.body_html == CURRENT_BODY
    assert row.name == CURRENT_NAME


def test_already_current_is_a_no_op(app, db, old_row):
    old_row.body_html = CURRENT_BODY
    db.session.commit()
    result = _run(app, CODE, "--commit")
    assert "already matches the current default" in result.output
    assert PrintTemplate.query.get(old_row.id).body_html == CURRENT_BODY


def test_hand_edited_row_is_refused_without_force(app, db, old_row):
    old_row.body_html = "<p>Our own locally rewritten oath text.</p>"
    db.session.commit()
    result = _run(app, CODE, "--commit")
    assert "hand-edited" in result.output
    assert "--force" in result.output
    assert (PrintTemplate.query.get(old_row.id).body_html
            == "<p>Our own locally rewritten oath text.</p>")


def test_force_overwrites_a_hand_edited_row(app, db, old_row):
    old_row.body_html = "<p>Our own locally rewritten oath text.</p>"
    db.session.commit()
    result = _run(app, CODE, "--commit", "--force")
    assert "--force given" in result.output
    assert PrintTemplate.query.get(old_row.id).body_html == CURRENT_BODY


def test_missing_row_is_reported_not_created(app, db):
    assert PrintTemplate.query.filter_by(code=CODE).first() is None
    result = _run(app, CODE)
    assert "No stored row" in result.output
    assert PrintTemplate.query.filter_by(code=CODE).first() is None


def test_unknown_code_is_a_clean_error(app, db):
    result = _run(app, "NOT_A_REAL_CODE")
    assert result.exit_code != 0
    assert "not a known print template code" in result.output


def test_a_row_still_on_the_original_generic_body_is_also_reset_safe(app, db):
    """PRINT_TEMPLATE_PREVIOUS_DEFAULTS holds every past body, not just
    the one immediately before the current default. A deployment that
    never ran the first reset (still on the very first generic wording,
    before Appendix A existed at all) must be just as resettable as one
    on the intermediate Appendix A wording -- neither looks hand-edited.
    """
    oldest_body = PRINT_TEMPLATE_PREVIOUS_DEFAULTS[CODE][0]
    assert oldest_body != PREVIOUS_BODY  # sanity: genuinely two different bodies
    row = PrintTemplate(code=CODE, name="Oath of Undertaking",
                        description="x", body_html=oldest_body,
                        paper_size="A4")
    db.session.add(row)
    db.session.commit()

    result = _run(app, CODE, "--commit")
    assert "APPLIED" in result.output
    assert "hand-edited" not in result.output
    assert PrintTemplate.query.get(row.id).body_html == CURRENT_BODY
