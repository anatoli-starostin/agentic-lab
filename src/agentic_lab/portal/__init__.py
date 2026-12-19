"""The lab's portal (lab.yaml `portal:`): a landing page for the lab's web pages, on the
tailnet. The pages live in git (a folder of a protected branch, changed by pull request)
and are served from it; a dashboard is a page whose JavaScript fetches live data through
the portal's read-only gateway, which holds the sources' keys (W&B, a bucket). No code of
anyone's runs on the portal."""
