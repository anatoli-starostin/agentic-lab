"""Agents learn about the lab's portal from their system prompt: how to publish a page (a
pull request to the content folder) and how a dashboard reads live data through the
gateway, all from lab.yaml's `portal:`, so it's never stale."""
from agentic_lab import agent_notes as AN
from agentic_lab import registry

from test_manager import EXAMPLE
from test_portal import portal_lab


def test_the_paragraph_comes_from_lab_yaml():
    lab = portal_lab()
    lab.data["hosts"]["portal-vm"]["tailnet_name"] = "portal-vm.example.ts.net"
    p = AN.portal_paragraph(lab)
    assert "https://portal-vm.example.ts.net" in p
    assert "portal/<name>/ in acme/general on main" in p and "page.yaml" in p
    assert "/p/<name>/" in p and "portal/README.md" in p
    assert "/gw/wandb/graphql" in p and "queries only" in p
    assert "/gw/data/<key>: reads the object lab-data/portal/<key>" in p
    assert "lab-data/portal/<name>/" in p and "never into git" in p
    assert "Never put a key in a page" in p
    assert AN.portal_paragraph(registry.load(EXAMPLE)) == ""      # no portal: nothing


def test_every_agent_gets_it():
    lab = portal_lab()
    assert AN.portal_paragraph(lab) in AN.instructions(lab, ["WANDB_API_KEY"])
    del lab.data["portal"]["sources"]
    p = AN.portal_paragraph(lab)
    assert "page.yaml" in p and "/gw/" not in p                   # pages only
