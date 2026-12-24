"""Builds the model and the agent for `engine: harness` or `engine: sdk`.

Both engines get the same tools, system prompt, skills and deny-all sandbox. `harness`
adds the context management that its published cost and accuracy figures rely on: large
tool results move out of the conversation and stay retrievable. `sdk` is the plain loop,
kept as a baseline for evals.

Everything in the harness that reaches outside is off: shell, web, subagents, sessions,
memory, and the environment plugin, which would put the repository's AGENTS.md into the
prompt. Its default prompt is not used either, because it tells the model to trust
`<system-reminder>` tags inside tool results, which here hold repository content.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal

from strands import Agent
from strands.hooks import HookProvider
from strands.models.bedrock import BedrockModel
from strands.models.model import CacheConfig, Model
from strands.models.openai import OpenAIModel
from strands.tools.executors import SequentialToolExecutor
from strands.vended_plugins.skills import AgentSkills, Skill
from strands_harness import create_harness

from remedy.config.models import ModelConfig
from remedy.config.secrets import Secret, read_secret, require_secret
from remedy.core.ports import RemedyError
from remedy.fixers.sandbox import DenySandbox
from remedy.fixers.tools import TOOL_NAMES

Engine = Literal["harness", "sdk"]
SKILL_TOOL: Final = "skills"
CONTEXT_TOOL: Final = "retrieve_context"
AGENT_NAME: Final = "remedy"
BUILTIN_SKILLS_DIR: Final = Path(__file__).resolve().parent / "skills"
TraceAttributes = Mapping[str, str | int | float | bool]


def allowed_tool_names(engine: Engine, with_skills: bool) -> frozenset[str]:
    names = set(TOOL_NAMES)
    if engine == "harness":
        names.add(CONTEXT_TOOL)
    if with_skills:
        names.add(SKILL_TOOL)
    return frozenset(names)


def load_skills(extra_dirs: Sequence[str]) -> list[Skill]:
    """Skills from the repository's skills directory and the mission's extra
    directories. Both are operator-controlled. A repository never supplies skills.

    A missing built-in directory is an error, not an empty set: a fixer that silently
    loses its expert notes would fix worse without saying so.
    """
    if not BUILTIN_SKILLS_DIR.is_dir():
        raise RemedyError(f"built-in skills directory is missing: {BUILTIN_SKILLS_DIR}")
    skills: list[Skill] = []
    for base in (BUILTIN_SKILLS_DIR, *(Path(d) for d in extra_dirs)):
        if not base.is_dir():
            raise RemedyError(f"skills directory is missing: {base}")
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                skills.append(Skill.from_file(child, strict=True))
    return skills


def make_model(config: ModelConfig, model_id: str, tags: Sequence[str]) -> Model:
    """A provider model with a token limit and no temperature.

    Bedrock uses the AWS credential chain. The other providers use an OpenAI-compatible
    endpoint with the key from the secret store, which never enters argv or a URL.
    """
    if config.provider == "bedrock":
        return BedrockModel(
            model_id=model_id,
            region_name=config.region,
            max_tokens=config.max_output_tokens,
            cache_config=CacheConfig(strategy="auto"),
            context_window_limit=config.context_window,
        )
    api_key = require_secret(Secret.LLM_API_KEY)
    params: dict[str, Any] = {"max_tokens": config.max_output_tokens}
    if config.provider == "litellm":
        extra: dict[str, Any] = {"metadata": {"tags": list(tags)}}
        if config.prompt_caching:
            extra["cache_control_injection_points"] = [
                {"location": "message", "role": "system"},
                {"location": "message", "index": -1},
            ]
        params["extra_body"] = extra
    return OpenAIModel(
        client_args={"base_url": config.base_url, "api_key": api_key},
        model_id=model_id,
        params=params,
        context_window_limit=config.context_window,
    )


def secret_values() -> list[str]:
    """The LLM key, for redaction from error text. Empty when it is not set."""
    value = read_secret(Secret.LLM_API_KEY)
    return [value] if value else []


def build_agent(
    *,
    engine: Engine,
    model: Model,
    tools: Sequence[Any],
    skills: Sequence[Skill],
    hooks: Sequence[HookProvider],
    system_prompt: str,
    trace_attributes: TraceAttributes,
) -> Agent:
    plugin = AgentSkills(skills=list(skills), strict=True) if skills else None
    if engine == "harness":
        agent = create_harness(
            model=model,
            tools=list(tools),
            builtin_tools=[],
            builtin_plugins=[],
            session=False,
            memory=False,
            background_tasks=False,
            caching=False,
            context_manager="auto",
            skills=plugin if plugin is not None else False,
            mcp_servers=None,
            system_prompt=system_prompt,
            hooks=list(hooks),
            sandbox=DenySandbox(),
            callback_handler=None,
            name=AGENT_NAME,
            trace_attributes=dict(trace_attributes),
            # One at a time: edits must not race, and the sandbox treats any process
            # that appears while a command runs as its descendant.
            tool_executor=SequentialToolExecutor(),
        )
    else:
        agent = Agent(
            model=model,
            tools=list(tools),
            plugins=[plugin] if plugin is not None else None,
            system_prompt=system_prompt,
            hooks=list(hooks),
            sandbox=DenySandbox(),
            callback_handler=None,
            context_manager=False,
            name=AGENT_NAME,
            trace_attributes=dict(trace_attributes),
            # One at a time: edits must not race, and the sandbox treats any process
            # that appears while a command runs as its descendant.
            tool_executor=SequentialToolExecutor(),
        )
    expected = allowed_tool_names(engine, with_skills=plugin is not None)
    actual = frozenset(agent.tool_names)
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        raise RemedyError(
            f"{engine} agent tools differ from the allowed set: "
            f"unexpected {extra}, missing {missing}"
        )
    return agent
