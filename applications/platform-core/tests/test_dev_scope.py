from app.workflow.teams import _classify_dev_scope, classify_task_complexity


def test_landing_page_with_negated_backend_is_frontend_only():
    assert (
        _classify_dev_scope(
            {"goal": "Build a responsive landing page. No backend or dependencies are needed."}
        )
        == "frontend"
    )
    assert (
        _classify_dev_scope(
            {"goal": "Tạo landing page bán chữ ký số, không cần backend."}
        )
        == "frontend"
    )


def test_positive_backend_requirement_remains_fullstack():
    assert (
        _classify_dev_scope(
            {"goal": "Build a landing page with a FastAPI backend."}
        )
        == "fullstack"
    )
    assert classify_task_complexity("Build a landing page with a FastAPI backend.") == "MEDIUM"


def test_long_landing_page_with_negated_stack_terms_stays_small():
    goal = (
        "Create a responsive landing page. No backend. No API. No database. "
        "No payment processing. Include an FAQ, benefits, pricing, and contact details. "
        + "Describe the layout and interactions clearly. " * 8
    )

    assert len(goal) > 450
    assert classify_task_complexity(goal) == "SMALL"


def test_multiple_positive_architecture_terms_are_large():
    assert (
        classify_task_complexity(
            "Build an enterprise microservice system with multi-tenant architecture."
        )
        == "LARGE"
    )
