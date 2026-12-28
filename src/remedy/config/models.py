"""Mission file schema. Unknown keys are errors: a typo must not weaken a limit."""

from __future__ import annotations

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from remedy.core.models import Severity

NAME = r"^[a-z0-9][a-z0-9-]{0,62}$"
SLUG = r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$"
RULE = r"^[A-Za-z0-9_-]+:[A-Za-z0-9_.*-]+$"


class Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Mode(StrEnum):
    REPORT = "report"
    PROPOSE = "propose"


RuleKey = Annotated[str, Field(pattern=RULE)]
GitLabUsername = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}$")]


class RuleFilter(Section):
    allow: tuple[RuleKey, ...] = Field(
        default=(), description="Exact keys or 'repo:*'. Empty means nothing is fixed."
    )
    deny: tuple[RuleKey, ...] = ()


class PathFilter(Section):
    allow: tuple[str, ...] = ("**",)
    deny: tuple[str, ...] = ()


class SonarConfig(Section):
    url: str = Field(pattern=r"^https?://[^\s?#]+$")
    project: str = Field(min_length=1)
    source: Literal["web_api", "mcp"] = "web_api"
    mcp_url: str | None = Field(
        default=None, description="Official SonarQube MCP server; default {url}/mcp"
    )
    branch: str | None = Field(
        default=None, description="Read issues of this branch (Developer Edition+)"
    )
    path_prefix: str = Field(
        default="", description="Directory of the Sonar project inside the repository"
    )
    timeout_seconds: float = Field(default=30, gt=0)

    @model_validator(mode="after")
    def _prefix_is_relative(self) -> SonarConfig:
        path = PurePosixPath(self.path_prefix)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("sonar.path_prefix must stay inside the repository")
        return self


class RepoConfig(Section):
    host: Literal["github", "gitlab"] = "github"
    slug: str = Field(
        pattern=SLUG, description="owner/name, or group/subgroup/name on GitLab"
    )
    base: str = "main"
    api_url: str = Field(
        default="https://api.github.com",
        description="https://HOST/api/v3 for GitHub Enterprise Server. "
        "On GitLab it defaults to {git_url}/api/v4",
    )
    git_url: str = Field(
        default="https://github.com",
        description="On GitLab, the address of your server; default https://gitlab.com",
    )

    @model_validator(mode="before")
    @classmethod
    def _gitlab_defaults(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("host") != "gitlab":
            return data
        git_url = data.get("git_url", "https://gitlab.com")
        api_url = f"{str(git_url).rstrip('/')}/api/v4"
        return {"api_url": api_url, **data, "git_url": git_url}

    @model_validator(mode="after")
    def _consistent(self) -> RepoConfig:
        if self.host == "github" and self.slug.count("/") != 1:
            raise ValueError("repo.slug must be owner/name on GitHub")
        # The token goes to both, so a leftover GitHub address must not receive it.
        if (
            self.host == "gitlab"
            and urlsplit(self.api_url).netloc != urlsplit(self.git_url).netloc
        ):
            raise ValueError("repo.api_url and repo.git_url must be the same server")
        return self


class SelectConfig(Section):
    severities: tuple[Severity, ...] = (
        Severity.BLOCKER,
        Severity.HIGH,
        Severity.MEDIUM,
    )
    rules: RuleFilter = RuleFilter()
    paths: PathFilter = PathFilter()
    max_issues_per_run: int = Field(default=20, ge=1, le=500)


class GroupConfig(Section):
    by: Literal["rule", "file", "rule_and_module"] = "rule_and_module"
    module_depth: int = Field(
        default=2, ge=0, description="Leading directories that name a module"
    )
    max_issues_per_pr: int = Field(default=5, ge=1, le=25)


class CommandFixer(Section):
    """A trusted, permissively licensed tool tried before the model."""

    name: str = Field(pattern=NAME)
    rules: tuple[RuleKey, ...]
    command: str = Field(
        min_length=1, description="May contain {paths}, replaced by quoted file paths"
    )


class FixConfig(Section):
    commands: tuple[CommandFixer, ...] = ()
    llm: bool = True
    max_attempts: int = Field(default=3, ge=1, le=10)
    max_changed_files: int = Field(default=8, ge=1)
    max_changed_lines: int = Field(default=200, ge=1)
    protected_paths: tuple[str, ...] = Field(
        default=(), description="Added to the built-in list, which cannot be removed"
    )
    allow_test_changes: bool = False
    playbooks: tuple[str, ...] = Field(
        default=(),
        description="Directories with your own <language>.md, added to the built-in "
        "expert notes",
    )


class VerifyConfig(Section):
    sonar: Literal["auto", "branch", "temp_project", "none"] = "auto"
    setup: tuple[str, ...] = Field(
        default=(), description="Run once per checkout, for example dependency install"
    )
    build: tuple[str, ...] = ()
    test: tuple[str, ...] = ()
    reports: tuple[str, ...] = Field(
        default=(),
        description="Commands that write analyzer reports, for example coverage",
    )
    scanner_properties: dict[str, str] = Field(
        default_factory=dict, description="Extra sonar.* analysis properties"
    )
    temp_project_prefix: str = Field(default="tmp-remedy-", min_length=4)
    command_timeout_seconds: float = Field(
        default=900, gt=0, le=7200, description="For all commands of one stage"
    )
    scan_timeout_seconds: float = Field(default=1800, gt=0)
    isolation: Literal["process", "sidecar"] = Field(
        default="sidecar",
        description="Who runs repository commands. `process` lets them read the "
        "agent's credentials: local development only",
    )
    sidecar_socket: str = "/run/remedy/workspace.sock"


class BudgetConfig(Section):
    tokens_per_group: int = Field(default=400_000, ge=1_000)
    tokens_per_run: int = Field(default=4_000_000, ge=1_000)
    usd_per_run: float | None = Field(default=None, gt=0)
    minutes_per_run: float = Field(default=90, gt=0)
    turns_per_attempt: int = Field(default=40, ge=1)


class DeliveryConfig(Section):
    draft: bool = True
    max_open_prs: int = Field(default=3, ge=1)
    labels: tuple[str, ...] = ("remedy",)
    branch_prefix: str = Field(default="remedy/", pattern=r"^[a-z0-9][a-z0-9-]*/$")
    merged_cooldown_days: int = Field(default=7, ge=0)
    retry_after_days: int = Field(default=14, ge=0)
    max_failures: int = Field(default=3, ge=1)
    status_issue: bool = Field(
        default=True,
        description="Remember failed attempts in one issue of the repository, so that "
        "the same issues are not tried every night. On GitHub it needs Issues: write",
    )
    reviewers: tuple[GitLabUsername, ...] = Field(
        default=(),
        description="GitLab usernames set as reviewers when a merge request is opened, "
        "so that the review bot starts. Needs repo.host: gitlab. GitLab CE keeps only "
        "one reviewer per merge request",
    )


class Price(Section):
    """USD per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_read: float | None = Field(
        default=None, ge=0, description="Default: the input price"
    )
    cache_write: float | None = Field(
        default=None, ge=0, description="Default: the input price"
    )

    def cost(
        self, uncached: int, output: int, cache_read: int, cache_write: int
    ) -> float:
        read = self.input if self.cache_read is None else self.cache_read
        write = self.input if self.cache_write is None else self.cache_write
        return (
            uncached * self.input
            + output * self.output
            + cache_read * read
            + cache_write * write
        ) / 1_000_000


class ModelConfig(Section):
    provider: Literal["litellm", "openai_compatible", "bedrock"] = "litellm"
    base_url: str | None = Field(
        default=None, description="Required unless provider is bedrock"
    )
    region: str | None = None
    default: str = Field(min_length=1)
    escalation: str | None = Field(
        default=None, description="Used from the second attempt on"
    )
    engine: Literal["harness", "sdk"] = "harness"
    max_output_tokens: int = Field(default=16_000, ge=256)
    context_window: int | None = Field(
        default=None,
        ge=8_000,
        description="Tokens the model accepts. Set it for models behind a gateway: "
        "without it the harness assumes 200k when it decides what to offload",
    )
    prompt_caching: bool = Field(
        default=False,
        description="Ask LiteLLM to add cache points; for Claude models behind it. "
        "Bedrock always caches where the model supports it.",
    )
    prices: dict[str, Price] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _endpoint(self) -> ModelConfig:
        if self.provider != "bedrock" and not self.base_url:
            raise ValueError("model.base_url is required unless provider is bedrock")
        return self


class TelemetryConfig(Section):
    capture_content: bool = Field(
        default=False, description="Put prompts and code in traces"
    )


class Mission(Section):
    mission: str = Field(pattern=NAME)
    mode: Mode = Mode.REPORT
    sonar: SonarConfig
    repo: RepoConfig
    select: SelectConfig = SelectConfig()
    group: GroupConfig = GroupConfig()
    fix: FixConfig = FixConfig()
    verify: VerifyConfig = VerifyConfig()
    budget: BudgetConfig = BudgetConfig()
    delivery: DeliveryConfig = DeliveryConfig()
    model: ModelConfig | None = None
    telemetry: TelemetryConfig = TelemetryConfig()

    @model_validator(mode="after")
    def _consistent(self) -> Mission:
        if self.delivery.reviewers and self.repo.host != "gitlab":
            raise ValueError("delivery.reviewers needs repo.host: gitlab")
        if self.mode is Mode.REPORT:
            return self
        if self.fix.llm and self.model is None:
            raise ValueError("model is required when fix.llm is true")
        if self.budget.usd_per_run is not None and self.fix.llm and self.model:
            wanted = {self.model.default, self.model.escalation} - {None}
            missing = sorted(str(m) for m in wanted if m not in self.model.prices)
            if missing:
                raise ValueError(
                    "budget.usd_per_run needs model.prices for: " + ", ".join(missing)
                )
        return self


class RepoOverrides(Section):
    """`.remedy.yaml` in the target repository. It is untrusted: it can only narrow."""

    enabled: bool = True
    deny_rules: tuple[RuleKey, ...] = ()
    deny_paths: tuple[str, ...] = ()
    max_issues_per_run: int | None = Field(default=None, ge=1)
    max_issues_per_pr: int | None = Field(default=None, ge=1)
    max_open_prs: int | None = Field(default=None, ge=1)
    max_changed_files: int | None = Field(default=None, ge=1)
    max_changed_lines: int | None = Field(default=None, ge=1)
