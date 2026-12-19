from typing import TypedDict


class SDLCState(TypedDict, total=False):
    project_id: str
    project_code: str
    task_id: str
    workflow_run_id: str
    autonomy_mode: str
    plan_only: bool
    plan_only_completed: bool
    complexity: str
    goal: str

    # BA Phase
    ba_notes: dict[str, str]
    external_docs_context: str
    clarification_questions: list[str]
    clarification_answers: str | None
    clarification_history: list[dict]
    clarification_round: int
    max_clarification_rounds: int
    srs_summary: str
    srs_path: str
    srs_document: str
    feature_list: list[dict]
    planned_files: list[str]
    api_contract: dict

    # Approval Gate
    approval_action: str
    approval_decision: str

    # DEV Phase
    git_branch: str
    arch_summary: str
    dev_changes: str
    dev_error: dict[str, str | None]
    review_notes: str
    changed_files: list[str]

    # TEST Phase
    test_status: str
    test_report: str
    test_attempts: list[dict]
    bugs: list[str]
    quality_passed: bool
    browser_qa: dict
    qa_profiles: dict[str, dict[str, str]]
    git_repo_url: str
    git_delivery: dict[str, str]

    # Loop & Output
    loop_count: int
    max_loops: int
    retry_count: int
    max_retries: int
    last_error_hash: str
    qa_feedback: str
    qa_retry_allowed: bool
    retry_stop_reason: str
    escalated: bool
    final_report: str
