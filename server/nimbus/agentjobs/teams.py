"""Whether Updraft would run a team, by its catalog (``GET /api/team-runs/catalog``).

The one rule every caller shares -- adding a team, launching a suite version, the preflight
and dispatch. The catalog's ``teams`` lists every pool, each agent with ``enabled``. A team
is *runnable* only with at least one enabled agent: Updraft answers a request naming any
other with ``400 invalid_team``, which refuses the request's other teams too. An agent
without ``enabled`` (an older Updraft, which listed only what it could run) is enabled.

What the catalog does not say is not held against a team: with no catalog, no ``teams`` in
it, or no ``agents`` on the pool, the team has no known problem.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.errors import BadRequestError

#: The catalog has no such pool.
TEAM_UNKNOWN = "team_unknown"
#: The pool is there, but none of its agents is enabled.
TEAM_DISABLED = "team_no_enabled_agent"


def listed_teams(catalog: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]] | None:
    """The catalog's pools by name, or ``None`` when it does not list them."""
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
