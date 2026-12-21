"""Whether Updraft would run a team, by its catalog (``GET /api/team-runs/catalog``).

The one rule every caller shares -- adding a team, launching a suite version, the preflight
and dispatch. The catalog's ``pools`` lists every pool, each agent with ``enabled``; its
``teams`` lists only what can run, the enabled agents of the pools that have one. An older
Updraft sends ``teams`` alone. A team is *runnable* only with at least one enabled agent:
Updraft answers a request naming any other with ``400 invalid_team``, which refuses the
request's other teams too. An agent without ``enabled`` is enabled.

What the catalog does not say is not held against a team: with no catalog, neither list in
it, or no ``agents`` on the pool, the team has no known problem.

The catalog describes the *active* config. Updraft pins a run key (one task and trial) to
the config its first accepted request found, and checks every later request against that
one. So the rule speaks only for runs not started yet; for one that may have started,
Updraft's answer decides (:func:`nimbus.agentjobs.benches.maybe_started`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.errors import BadRequestError

#: The catalog has no such pool.
TEAM_UNKNOWN = "team_unknown"
#: The pool is there, but none of its agents is enabled.
TEAM_DISABLED = "team_no_enabled_agent"
#: Updraft's disposition for a request naming a team it cannot run.
INVALID_TEAM = "invalid_team"
#: What holding one team back while the others start means for it.
CONFIG_KEPT = (
    "Fix it before the other teams start: a task and trial keep the config they start with, "
    "so a team fixed later needs a new benchmark"
)
#: Why a team refused by a run that has started stays refused.
NEEDS_NEW_BENCHMARK = (
    "this task and trial keep the config they started with, so changing Updraft now does not "
    "help: run the team in a new benchmark"
)


def listed_teams(catalog: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]] | None:
    """The catalog's pools by name (``pools``, else an older Updraft's ``teams``), or
    ``None`` when it lists neither."""
    listed = (catalog or {}).get("pools")
    if not isinstance(listed, list):
        listed = (catalog or {}).get("teams")
    if not isinstance(listed, list):
        return None
    return {str(entry.get("name")): entry for entry in listed if isinstance(entry, Mapping)}


def agents_by_state(
    entry: Mapping[str, Any],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]] | None:
    """A pool's enabled and disabled agents, or ``None`` when the catalog does not say."""
    agents = entry.get("agents")
    if not isinstance(agents, list):
        return None
    found = [agent for agent in agents if isinstance(agent, Mapping)]
    return (
        [agent for agent in found if agent.get("enabled") is not False],
        [agent for agent in found if agent.get("enabled") is False],
    )


def config_version(catalog: Mapping[str, Any] | None) -> int | None:
    """The published config version the catalog describes, when it says."""
    version = (catalog or {}).get("configVersion")
    return version if type(version) is int else None


def single_agent_pools(catalog: Mapping[str, Any] | None) -> list[str] | None:
    """The pools with exactly one enabled agent in the catalog's config: what a run started
    on it is later held to. ``None`` when the catalog does not name its version or pools, so
    it is evidence of nothing."""
    listed = listed_teams(catalog)
    if listed is None or config_version(catalog) is None:
        return None
    return sorted(
        name
        for name, entry in listed.items()
        if (agents := agents_by_state(entry)) is not None and len(agents[0]) == 1
    )


def agent_names(agents: Iterable[Mapping[str, Any]]) -> str:
    return ", ".join(str(agent.get("name")) for agent in agents)


def team_problems(
    teams: Iterable[str], catalog: Mapping[str, Any] | None
) -> dict[str, dict[str, str]]:
    """Why each of ``teams`` that is not runnable is not (``{code, message}``), by team."""
    listed = listed_teams(catalog)
    if listed is None:
        return {}
    problems: dict[str, dict[str, str]] = {}
    for team in teams:
        entry = listed.get(team)
        if entry is None:
            problems[team] = {
                "code": TEAM_UNKNOWN,
                "message": f"{team}: not a pool in Updraft's catalog",
            }
            continue
        agents = agents_by_state(entry)
        if agents is None or agents[0]:
            continue
        disabled = agent_names(agents[1])
        problems[team] = {
            "code": TEAM_DISABLED,
            "message": f"{team}: no enabled agent in Updraft "
            + (f"(disabled: {disabled})" if disabled else "(the pool has no agents)"),
        }
    return problems


def require_runnable(teams: Iterable[str], catalog: Mapping[str, Any] | None) -> None:
    """Refuse ``teams`` when any is not runnable, naming each and why."""
    problems = team_problems(teams, catalog)
    if problems:
        raise BadRequestError(
            "Updraft cannot run "
            + ("this team: " if len(problems) == 1 else "these teams: ")
            + "; ".join(problem["message"] for problem in problems.values()),
            detail={
                "teams": [
                    {"team": team, "code": problem["code"]} for team, problem in problems.items()
                ]
            },
        )
