from typing import TypedDict


class SDLCState(TypedDict, total=False):
    project_id: str
    project_code: str
    task_id: str
    workflow_run_id: str
    autonomy_mode: str
    complexity: str
    goal: str

    # BA Phase
    ba_notes: dict[str, str]
    srs_summary: str
    srs_path: str

    # Approval Gate
    approval_action: str
    approval_decision: str

    # DEV Phase
    git_branch: str
    arch_summary: str
    dev_changes: str
    review_notes: str

    # TEST Phase
    test_status: str
    test_report: str
    test_attempts: list[dict]
    bugs: list[str]
    quality_passed: bool

    # Loop & Output
    loop_count: int
    max_loops: int
    escalated: bool
    final_report: str
