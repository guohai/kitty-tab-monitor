import unittest

from kitty_tab_monitor.detector import (
    decision_signature,
    interaction_surface,
    looks_like_classifier_retry_offer,
    looks_like_decision,
    looks_like_pager,
    signature,
)
from kitty_tab_monitor.keep_awake import has_running_task


def window(*cmdlines):
    return {
        "foreground_processes": [
            {"cmdline": command} for command in cmdlines
        ]
    }


class ReportedScreenRegressionTests(unittest.TestCase):
    def test_design_confirmation_summaries_are_candidates(self):
        screens = (
            (
                "Three approaches:\n"
                "1. Attachments table.\n"
                "2. Nullable message columns.\n"
                "3. JSONB content parts.\n\n"
                "I recommend 1. Sound right? If yes, I'll present the full design.\n"
                "✻ Sautéed for 23s · done"
            ),
            (
                "Section 5 of 5 - Config, failure modes, testing, and slicing\n"
                "The invariant: a message and its attachments are inserted together.\n\n"
                "That's the whole design. If it looks right, I'll write the spec, "
                "self-review, commit, and hand it to you before planning.\n"
                "✻ Sautéed for 14s · done"
            ),
        )

        for screen in screens:
            with self.subTest(screen=screen[-80:]):
                self.assertTrue(looks_like_decision(screen, 40)[0])
                self.assertFalse(has_running_task(window(), screen))

    def test_tool_approval_menus_are_candidates(self):
        screens = (
            (
                "Tool use\n\n"
                "Agent(Documentation task)\n"
                "Launch a new agent\n\n"
                "Do you want to proceed?\n"
                "❯ 1. Yes\n"
                "  2. Yes, and don't ask again for Agent commands in /home/user/Dev/project\n"
                "  3. No"
            ),
            (
                "Bash command\n"
                "│ bash scripts/sync-prod-env.sh\n"
                "Run the production environment sync\n"
                "This command requires approval\n"
                "Do you want to proceed?\n"
                "❯ 1. Yes\n"
                "  2. Yes, and don't ask again for: bash scripts/sync-prod-env.sh\n"
                "  3. Yes, and switch to auto mode\n"
                "  4. No\n"
                "Esc to cancel · Tab to amend"
            ),
        )

        for screen in screens:
            with self.subTest(screen=screen[:40]):
                self.assertTrue(looks_like_decision(screen, 40)[0])
                self.assertFalse(has_running_task(window(), screen))

    def test_new_approval_menu_wins_over_background_shell_status(self):
        screen = (
            "Both background tasks will report in, then the full generator.\n"
            "✻ Baked for 51s · done · 1 shell still running\n"
            "❯ continue\n"
            "● Reading 1 file, running 1 shell command…\n"
            "Bash command\n"
            "│ pgrep -fc gen_level 2>/dev/null; "
            "pgrep -fc generate-lingo-wordlist; "
            "ps -o pid,etime -C curl | tail -6\n"
            "Check generator worker liveness\n"
            "This command requires approval\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. Yes, and don't ask again for: ps -o pid,etime -C curl\n"
            "  3. Yes, and switch to auto mode\n"
            "  4. No\n"
            "Esc to cancel · Tab to amend\n"
            "5 tasks (4 done, 1 in progress, 0 open)\n"
            "◼ Invoke writing-plans after spec approval"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        self.assertFalse(has_running_task(window(), screen))
        surface = interaction_surface(screen, 40)
        self.assertIn("pgrep -fc gen_level", surface)
        self.assertIn("❯ 1. Yes", surface)
        self.assertNotIn("1 shell still running", surface)
        self.assertNotIn("5 tasks", surface)

    def test_running_wait_is_not_sent_to_the_llm(self):
        screen = (
            "Agent(Final review)\n"
            "Error: the model is temporarily unavailable, so auto mode cannot "
            "determine the safety of Agent right now.\n"
            "Bash(sleep 540; echo done-waiting)\n"
            "Running… (8m 58s · timeout 9m 20s)\n"
            "✢ Working… (55m 9s · ↓ 30.6k tokens)\n"
            "❯\n"
            "auto mode on · esc to interrupt · for agents"
        )

        self.assertTrue(has_running_task(window(), screen))

    def test_background_agent_panel_after_continue_is_still_running(self):
        screen = (
            "Task 7 just started. These tests take a while.\n"
            "✻ Waiting for 1 background agent to finish\n"
            "❯ continue\n"
            "manual mode on · ↓ to manage\n"
            "● main\n"
            "◯ general-purpose  Reading r2.rs and session.rs  "
            "8h 39m · ↓ 12.4k tokens"
        )

        self.assertTrue(has_running_task(window(), screen))

    def test_completed_status_and_task_lists_are_passive(self):
        screens = (
            (
                "Where everything stands\n"
                "1. Phone in hand -> run the on-device checklist.\n"
                "2. Authenticate the CLI -> push branches and open PRs.\n"
                "3. The independent review stays queued.\n\n"
                "Crunched for 2m 54s · done\n"
                "❯\n"
                "auto mode on · for agents"
            ),
            (
                "That empties the queue of buildable work.\n"
                "Still blocked only by things outside the repository.\n\n"
                "✻ Sautéed for 8m 8s · done\n"
                "5 tasks (0 done, 1 in progress, 4 open)\n"
                "◼ Clarifying questions\n"
                "◻ Propose approaches\n"
                "◻ Present design sections\n"
                "❯\n"
                "auto mode on · for agents"
            ),
        )

        for screen in screens:
            with self.subTest(screen=screen[:40]):
                self.assertFalse(looks_like_decision(screen, 40)[0])
                self.assertFalse(has_running_task(window(), screen))

    def test_diff_pager_is_passive_and_never_needs_q(self):
        screen = (
            "diff --git a/config.example.yaml b/config.example.yaml\n"
            "@@ -31,7 +31,12 @@ audio:\n"
            "- capture_device: device\n"
            "+ capture_device: renamed-device\n"
            "(END)\n"
            '[session] 0:shell- 1:git* "host" 23:03 05-Sep-26'
        )

        self.assertTrue(looks_like_pager(screen))
        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_classifier_blocked_retry_summary_uses_local_recovery(self):
        screen = (
            "The classifier is blocking every execution again, including SSH.\n"
            "The operation is fully scripted and safe to hand over.\n"
            "Or, as ever: say \"retry\" when you'd rather I run it.\n"
            "✻ Sautéed for 3m 45s · done\n"
            "❯\n"
            "auto mode on (shift+tab to cycle) · for agents"
        )

        self.assertTrue(looks_like_classifier_retry_offer(screen, 40))

    def test_typed_continue_is_a_local_candidate(self):
        screen = (
            "Slice finished and all checks passed.\n"
            "✻ Crunched for 12m 57s · done\n"
            "❯ continue\n"
            "auto mode on · for agents"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])

    def test_wrapped_lettered_product_choice_survives_task_panel(self):
        screen = (
            "❯ B, paid raises the quotas\n"
            "B locked: every feature remains available free.\n\n"
            "Next question - the last product-shaped choice: payment rails.\n"
            "- A. Platform billing only at launch, with receipt verification\n"
            "  and the backend flipping the user's tier\n"
            "- B. Platform billing plus web checkout, with webhooks\n"
            "  and two entitlement sources to reconcile\n"
            "- C. Defer the processor, build quota enforcement now,\n"
            "  and wire billing in a fast-follow slice\n\n"
            "My lean: C, because entitlements are the core dependency.\n"
            "✻ Brewed for 20s · done\n"
            "5 tasks (0 done, 1 in progress, 4 open)\n"
            "◼ Clarifying questions\n"
            "◻ Propose approaches\n"
            "◻ Present design sections\n"
            "◻ Write and review spec\n"
            "◻ Invoke writing-plans\n"
            "100% context used\n"
            "────────────────────────────────────────\n"
            "❯\n"
            "────────────────────────────────────────\n"
            "auto mode on · ctrl+t to hide tasks · /diff to hide diff"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        surface = interaction_surface(screen, 40)
        self.assertIn("- A. Platform billing only", surface)
        self.assertIn("My lean: C", surface)
        self.assertNotIn("5 tasks", surface)

    def test_numbered_approaches_with_parenthesized_question_are_a_candidate(self):
        screen = (
            "The remaining decisions cluster into three architectures:\n\n"
            "Approach 1 - Generate everything with the LLM.\n\n"
            "Approach 2 - Curated core plus personalization (recommended).\n\n"
            "Approach 3 - Dedicated provider for every function.\n\n"
            "Why 2: it provides stable entities while providers remain swappable.\n\n"
            "Go with 2? (Or push back on any piece.)\n"
            "✻ Worked for 44s · done\n"
            "5 tasks (1 done, 1 in progress, 3 open)\n"
            "✔ Clarifying questions\n"
            "◼ Propose approaches\n"
            "◻ Present design sections\n"
            "❯\n"
            "auto mode on · for agents"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        surface = interaction_surface(screen, 40)
        self.assertIn("Approach 1", surface)
        self.assertIn("Approach 3", surface)
        self.assertIn("Go with 2?", surface)
        self.assertNotIn("5 tasks", surface)

    def test_design_section_confirmation_survives_task_panel(self):
        screen = (
            "Section 2 of 6 - Data model\n\n"
            "domain.items - canonical records\n"
            "  id, name, level, created_at\n"
            "domain.user_items - one user's relationship to one record\n"
            "  id, user_id, item_id, state, scheduling jsonb\n"
            "domain.events - append-only activity log\n"
            "  id, user_id, item_id, event_type, occurred_at\n\n"
            "Transient counters live in the cache; durable state remains in the "
            "database. Shared generated content uses a coarse profile key.\n\n"
            "Good?\n"
            "✻ Churned for 16s · done\n"
            "5 tasks (2 done, 1 in progress, 2 open)\n"
            "✔ Clarifying questions\n"
            "✔ Propose approaches\n"
            "◼ Present design sections\n"
            "◻ Write and review spec\n"
            "◻ Invoke writing-plans\n"
            "────────────────────────────────────────\n"
            "❯\n"
            "────────────────────────────────────────\n"
            "auto mode on · ctrl+t to hide tasks · /diff to hide diff"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        surface = interaction_surface(screen, 40)
        self.assertIn("Section 2 of 6", surface)
        self.assertIn("Good?", surface)
        self.assertNotIn("5 tasks", surface)

    def test_unlisted_language_prefixed_choices_use_structure(self):
        screen = (
            "هذه ثلاثة مسارات:\n"
            "مسار 1 - استخدام النموذج فقط.\n"
            "مسار 2 - بيانات أساسية مع تخصيص.\n"
            "مسار 3 - مزود متخصص لكل وظيفة.\n"
            "التوصية هي المسار الثاني.\n"
            "✻ Worked for 20s · done\n"
            "❯\n"
            "auto mode on · for agents"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        surface = interaction_surface(screen, 40)
        self.assertIn("مسار 1", surface)
        self.assertIn("مسار 3", surface)
        self.assertIn("التوصية هي المسار الثاني", surface)

    def test_newer_shell_prompt_supersedes_agent_question_in_scrollback(self):
        response = (
            "Approach 1 - First architecture.\n"
            "Approach 2 - Recommended architecture.\n"
            "Approach 3 - Third architecture.\n"
            "Go with 2? (Or push back.)\n"
            "✻ Worked for 44s · done\n"
        )

        prompts = (
            "# user@host in ~/Dev/project [6:21:21]\n$",
            "user@host:~/Dev/project$",
            "user@host ~/Dev/project % git status",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                screen = response + prompt
                self.assertFalse(looks_like_decision(screen, 40)[0])
                self.assertEqual(
                    interaction_surface(screen, 40),
                    prompt.splitlines()[-1],
                )

    def test_question_text_that_mentions_agents_is_not_filtered_as_ui(self):
        screen = (
            "Should this behavior be enabled for agents?\n"
            "✻ Worked for 4s · done\n"
            "❯\n"
            "auto mode on · for agents"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])

    def test_shell_owned_program_prompt_is_still_a_decision(self):
        screen = (
            "Old agent question?\n"
            "✻ Worked for 4s · done\n"
            "user@host:~/Dev/project$ package-manager install\n"
            "Install the selected packages? [Y/n]"
        )

        self.assertTrue(looks_like_decision(screen, 40)[0])
        surface = interaction_surface(screen, 40)
        self.assertTrue(surface.startswith("user@host:"))
        self.assertIn("[Y/n]", surface)

    def test_passive_remote_shell_text_is_not_a_decision(self):
        screen = (
            "user@remote [mosh] tmux attach -t project\n"
            '[session] 0:agent* 1:shell- "host" 19:49 06-Sep-26'
        )

        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_tmux_clock_and_activity_counters_do_not_change_signatures(self):
        first = (
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. No\n"
            "Working for 2m 04s · ↓ 1.2k tokens\n"
            '[project] 0:agent* 1:shell- "task" 07:31 04-Sep-26'
        )
        second = first.replace("2m 04s", "2m 59s").replace(
            "1.2k", "1.8k"
        ).replace("07:31", "07:32")

        self.assertEqual(signature(first, 40), signature(second, 40))
        self.assertEqual(
            decision_signature(first, 40),
            decision_signature(second, 40),
        )


if __name__ == "__main__":
    unittest.main()
