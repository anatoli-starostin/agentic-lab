"""A request for permission explains itself (#133 follow-up): whoever decides it (the member,
or the judge by their permission bible) sees only the request. A long run carries a
description of the experiment; agents are told to show what a command does and why."""
from agentic_lab.broker import core as C
from agentic_lab.manager.brain import system_prompt as manager_prompt
from agentic_lab.worker import tasks as T
from agentic_lab.worker.runner import _system_prompt as worker_prompt

from test_runs import call, runner_for, tools

DESC = ("Seed 2 of the global-singles ladder: the s1 config (3ff2bc4c, val bpb 1.15723) "
        "with only random_seed changed; the run the task asks for; gpustar, ~1 h.")


def test_a_long_run_needs_a_description_and_keeps_it(tmp_path):
    tasks, runs, units, runner, t = runner_for(tmp_path)
    tool = next(x for x in runner._run_tools(t, tasks, {}) if x.name == "start_run")
    assert "description" in tool.input_schema["required"]
    assert "reference run" in tool.description
    h, _ = tools(runner, t, tasks, {})
    call(h["start_run"], {"name": "s2", "command": "python train.py --seed 2",
                          "description": DESC})
    r, = runs.all()
    assert runs.get(r["id"])["description"] == DESC


def test_its_description_is_what_the_decider_reads_as_the_agents_reason():
    about = C.summary("mcp__lab__start_run", {"name": "s2", "command": "python train.py",
                                              "description": DESC + " x" * 400})
    assert about["why"].startswith("Seed 2 of the global-singles ladder")
    assert len(about["why"]) <= C.WHY_CHARS + 3          # longer than before (200), still cut
    assert len(about["why"]) > 200


def test_agents_are_told_to_make_requests_explain_themselves():
    task = T.Task(id="t-1", instruction="x", requester="alice", manager="mgr-alice")
    w = worker_prompt("worker-a", task)
    assert "A request for permission must explain itself" in w
    assert "not hidden in a script or env file" in w and "not \"Run curl\"" in w
    assert "what changes vs which reference run" in w
    m = manager_prompt("mgr-alice", "lab")
    assert "Such a request must explain itself" in m
    assert "Don't resubmit the same request unchanged" in m
