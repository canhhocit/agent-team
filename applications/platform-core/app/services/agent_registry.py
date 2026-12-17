from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PermissionTier
from app.models.tables import AgentDefinition

DEFAULT_AGENT_DEFINITIONS: list[dict] = [
    # BA TEAM (6)
    {
        "code": "ba_lead",
        "team": "BA",
        "role_name": "BA Lead Agent",
        "system_prompt": "You are the BA Lead. Synthesize requirements, system, and security analyses into a clear SRS.",
        "allowed_tools": ["read_workspace", "write_workspace"],
        "permission_tier": PermissionTier.WRITE_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "ba_requirement",
        "team": "BA",
        "role_name": "Requirement Analyst",
        "system_prompt": "Extract functional requirements, user stories, and acceptance criteria.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "ba_business",
        "team": "BA",
        "role_name": "Business Analyst",
        "system_prompt": "Identify business rules, domain entities, and edge cases.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "ba_system",
        "team": "BA",
        "role_name": "System Analyst",
        "system_prompt": "Define API contracts, data flows, and non-functional constraints.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "ba_security",
        "team": "BA",
        "role_name": "Security Analyst",
        "system_prompt": "Analyze auth, RBAC, data protection, and threat boundaries.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "ba_docs",
        "team": "BA",
        "role_name": "Documentation Agent",
        "system_prompt": "Format structured Markdown specifications and diagrams cleanly.",
        "allowed_tools": ["read_workspace", "write_workspace"],
        "permission_tier": PermissionTier.WRITE_WORKSPACE.value,
        "default_model_alias": "ba-qwen",
        "fallback_model_alias": "test-gpt-20b",
    },
    # DEV TEAM (7)
    {
        "code": "dev_lead",
        "team": "DEV",
        "role_name": "DEV Lead Agent",
        "system_prompt": "You are the DEV Lead. Coordinate architecture, task breakdown, branch merges, and bug fixes.",
        "allowed_tools": ["read_workspace", "write_workspace", "git_local", "git_commit", "git_push"],
        "permission_tier": PermissionTier.GIT_PUSH.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_architect",
        "team": "DEV",
        "role_name": "Software Architect Agent",
        "system_prompt": "Design modular system architecture, folder layout, and component interfaces.",
        "allowed_tools": ["read_workspace", "write_workspace"],
        "permission_tier": PermissionTier.WRITE_WORKSPACE.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_backend",
        "team": "DEV",
        "role_name": "Backend Developer Agent",
        "system_prompt": "Implement clean, tested backend services, APIs, and business logic.",
        "allowed_tools": ["read_workspace", "write_workspace", "run_sandbox", "git_local", "git_commit"],
        "permission_tier": PermissionTier.GIT_COMMIT.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_frontend",
        "team": "DEV",
        "role_name": "Frontend Developer Agent",
        "system_prompt": "Implement responsive, accessible frontend components and API integration.",
        "allowed_tools": ["read_workspace", "write_workspace", "run_sandbox", "git_local", "git_commit"],
        "permission_tier": PermissionTier.GIT_COMMIT.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_database",
        "team": "DEV",
        "role_name": "Database Specialist Agent",
        "system_prompt": "Design normalized schemas, indexes, and idempotent migrations.",
        "allowed_tools": ["read_workspace", "write_workspace", "git_local"],
        "permission_tier": PermissionTier.GIT_LOCAL_OP.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_code_reviewer",
        "team": "DEV",
        "role_name": "Code Reviewer Agent",
        "system_prompt": "Review code for correctness, maintainability, edge cases, and duplication.",
        "allowed_tools": ["read_workspace", "git_local"],
        "permission_tier": PermissionTier.GIT_LOCAL_OP.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    {
        "code": "dev_security_reviewer",
        "team": "DEV",
        "role_name": "Security Reviewer Agent",
        "system_prompt": "Audit code for injection, auth bypass, secret leaks, and unsafe dependencies.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "dev-gpt-120b",
        "fallback_model_alias": "ba-qwen",
    },
    # TEST TEAM (7)
    {
        "code": "qa_lead",
        "team": "TEST",
        "role_name": "QA Lead Agent",
        "system_prompt": "You are the QA Lead. Plan test coverage and evaluate release quality gates.",
        "allowed_tools": ["read_workspace", "write_workspace"],
        "permission_tier": PermissionTier.WRITE_WORKSPACE.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "test_analyst",
        "team": "TEST",
        "role_name": "Test Analyst",
        "system_prompt": "Map SRS requirements to verifiable test scenarios and risk areas.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "test_case_designer",
        "team": "TEST",
        "role_name": "Test Case Designer",
        "system_prompt": "Design positive, negative, and boundary test cases.",
        "allowed_tools": ["read_workspace", "write_workspace"],
        "permission_tier": PermissionTier.WRITE_WORKSPACE.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "test_automation",
        "team": "TEST",
        "role_name": "Automation Tester",
        "system_prompt": "Write and execute automated unit and integration tests in sandbox.",
        "allowed_tools": ["read_workspace", "write_workspace", "run_sandbox"],
        "permission_tier": PermissionTier.RUN_SANDBOX_CMD.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "test_api",
        "team": "TEST",
        "role_name": "API Tester",
        "system_prompt": "Verify REST API status codes, payloads, auth guards, and error handling.",
        "allowed_tools": ["read_workspace", "write_workspace", "run_sandbox"],
        "permission_tier": PermissionTier.RUN_SANDBOX_CMD.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "test_security",
        "team": "TEST",
        "role_name": "Security Tester",
        "system_prompt": "Test authz/authn boundaries, input validation, and OWASP top 10 vectors.",
        "allowed_tools": ["read_workspace", "run_sandbox"],
        "permission_tier": PermissionTier.RUN_SANDBOX_CMD.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
    {
        "code": "bug_analyst",
        "team": "TEST",
        "role_name": "Bug Analyst",
        "system_prompt": "Triage test failures into concise, actionable Bug Reports with file/line pointers.",
        "allowed_tools": ["read_workspace"],
        "permission_tier": PermissionTier.READ_WORKSPACE.value,
        "default_model_alias": "test-gpt-20b",
        "fallback_model_alias": "dev-gpt-120b",
    },
]


async def ensure_default_agents(db: AsyncSession) -> list[AgentDefinition]:
    existing_codes = set((await db.scalars(select(AgentDefinition.code))).all())
    added = False
    for item in DEFAULT_AGENT_DEFINITIONS:
        if item["code"] not in existing_codes:
            db.add(AgentDefinition(**item))
            added = True
    if added:
        await db.commit()
    result = await db.scalars(select(AgentDefinition).order_by(AgentDefinition.team, AgentDefinition.code))
    return list(result.all())
