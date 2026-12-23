"""The loop's plain on/off settings: each must be a JSON boolean, never a truthy string."""
from __future__ import annotations

# The on/off switches `set`, `init` and the settings form each move with ``--<key> on|off`` (or
# the form's checkbox): one list, so a new switch is added once for all three (#323).
SWITCHES = ("review_after_ci", "fix_ci", "ci_webhook", "comment_webhook", "protection_webhook",
            "fixer_scope_lock", "bounce_before_review", "adjudicator_approves", "adjudicator_file_issues", "adjudicator_ruled_round", "change_proof",
            "main_flake_rerun", "pr_infra_rerun", "update_behind", "review_only_update", "review_only_rerequest_grants",
            "kind_labels")

# key -> what the message says after "must be a JSON boolean"
_BOOLEANS = {
    "unattended_fixer_push": "; only explicit true authorizes unattended fixer pushes",
    "review_after_ci": " (true holds a review until the head's checks finish)",
    "review_only_update": " (true lets the host push a clean merge of the base into a "
                          "review-only PR)",
    "review_only_rerequest_grants": " (true lets a maintainer's GitHub re-request at a review-only "
                                    "PR's cap grant one more verdict)",
    "kind_labels": " (true has each review name the pull request's kind, which the host labels)",
    "fixer_scope_lock": " (true holds a fix round that changes files its findings do not name)",
    "bounce_before_review": " (false lets a fixer head with no test, or a finding the fixer marks "
                            "not fixed, go straight to its review)",
    "adjudicator_approves": " (true lets an ACCEPT ruling approve as the adjudicator and "
                            "dismiss the change request it overruled)",
    "adjudicator_file_issues": " (true files the findings a ruling lets through as issues)",
    "adjudicator_ruled_round": " (false leaves an unfinished-work REJECT to the operator instead "
                               "of granting its ruled round)",
    "change_proof": " (true runs a reviewed head's changed tests on its merge base and at the head)",
    "main_flake_rerun": " (true reruns main's failed jobs once when they look like a flake)",
    "pr_infra_rerun": " (true reruns a PR's jobs that failed before any test ran, once per head)",
    "update_behind": " (true merges the base into a behind loop PR, keeping a clean merge's approval)",
    "fix_ci": " (true hands a failed required check on a fixer's PR to the fixer)",
    "ci_webhook": " (true acts on a finished CI run when GitHub reports it, not at the next sweep)",
    "comment_webhook": " (true wakes the issue fixer on a maintainer's reply when GitHub reports it)",
    "protection_webhook": " (true re-runs the protection check when the base's rules change)",
    "attribution": " (true signs what the loop posts; false turns it off)",
}


def check(loop: dict, where: str) -> None:
    """Raise ``ConfigError`` for the first setting in ``loop`` that is not a JSON boolean."""
    from . import ConfigError   # here, not module level: the package imports this module
    for key, tail in _BOOLEANS.items():
        if type(loop[key]) is not bool:
            raise ConfigError(f"{where}: '{key}' must be a JSON boolean{tail}")
