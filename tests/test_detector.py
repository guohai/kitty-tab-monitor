import unittest
import re

from kitty_tab_monitor.detector import (
    StabilityTracker,
    decision_signature,
    interaction_surface,
    looks_like_auto_mode_failure,
    looks_like_classifier_retry_offer,
    looks_like_decision,
    looks_like_pager,
    looks_like_password,
    signature,
)


class StabilityTests(unittest.TestCase):
    def test_tmux_status_line_does_not_reset_screen_stability(self):
        prompt = "Do you want to proceed?\n1. Yes\n2. No\n\n"
        status_pairs = (
            (
                '[session_a]0:claude* 1:zsh- "task" 23:40 24-Aug-26',
                '[session_a]0:claude* 1:zsh- "task" 23:41 24-Aug-26',
            ),
            (
                '[session_b] 0:claude* 1:zsh- "task" 07:29 04-Sep-26',
                '[session_b] 0:claude* 1:zsh- "task" 07:30 04-Sep-26',
            ),
            (
                "[session_c] 2:agent* 3:shell- host=devbox load=10%",
                "[session_c] 2:agent* 3:shell- host=devbox load=11%",
            ),
            (
                '[lab_session_0:shell* 1:worker- 2:logs "" 02:16 06-Sep-26',
                '[lab_session_0:shell* 1:worker- 2:logs "" 02:17 06-Sep-26',
            ),
        )
        for first_status, second_status in status_pairs:
            with self.subTest(status=first_status):
                first = prompt + first_status
                second = prompt + second_status

                self.assertEqual(signature(first, 40), signature(second, 40))

                tracker = StabilityTracker(stable_polls=2, capture_lines=40)
                tracker.update(1, first)
                state, _signature = tracker.update(1, second)

                self.assertTrue(tracker.is_paused(state))

    def test_claude_activity_timers_do_not_reset_screen_stability(self):
        prompt = (
            "Bash command · from the general-purpose agent\n"
            "flutter test test/deck_api_test.dart\n"
            "Do you want to proceed?\n"
            "1. Yes\n"
            "2. Yes, and don’t ask again for: flutter test *\n"
            "3. No\n"
        )
        first = (
            "* Smooshing… (34m 16s · ↓ 86.0k tokens)\n"
            + prompt
            + "◯ general-purpose  Deck task  6h 46m 13s · ↓ 48.8k tokens"
        )
        second = (
            "* Smooshing… (34m 18s · ↓ 87.4k tokens)\n"
            + prompt
            + "◯ general-purpose  Deck task  6h 46m 15s · ↓ 49.1k tokens"
        )

        self.assertEqual(signature(first, 40), signature(second, 40))

        tracker = StabilityTracker(stable_polls=2, capture_lines=40)
        tracker.update(1, first)
        state, _signature = tracker.update(1, second)

        self.assertTrue(tracker.is_paused(state))

    def test_claude_running_status_glyph_does_not_reset_stability(self):
        first = (
            "● Running 1 shell command…\n"
            "Bash command\n"
            "echo safe\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No"
        )
        second = first.replace("● Running", "Running")

        self.assertEqual(signature(first, 40), signature(second, 40))

    def test_decision_signature_ignores_surrounding_activity(self):
        prompt = (
            "Bash command\n"
            "chmod +x scripts/sync-prod-env.sh && bash scripts/sync-prod-env.sh\n"
            "Run shell command\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel · Tab to amend"
        )
        first = "● Running 1 shell command…\n" + prompt + "\nold footer"
        second = "Running 1 shell command…\n" + prompt + "\nnew footer"

        self.assertEqual(
            decision_signature(first, 40),
            decision_signature(second, 40),
        )

    def test_decision_signature_changes_with_command_or_selection(self):
        base = (
            "Bash command\n"
            "echo first\n"
            "Run shell command\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel"
        )

        self.assertNotEqual(
            decision_signature(base, 40),
            decision_signature(base.replace("echo first", "echo second"), 40),
        )
        self.assertNotEqual(
            decision_signature(base, 40),
            decision_signature(base.replace("❯ 1. Yes\n2. No", "1. Yes\n❯ 2. No"), 40),
        )

    def test_tmux_padding_does_not_hide_decision_prompt(self):
        screen = (
            "Do you want to proceed?\n"
            "1. Yes\n"
            "2. No\n"
            + ("\n" * 20)
            + '[session_a]0:claude* 1:zsh- "task" 00:18 25-Aug-26'
        )

        self.assertTrue(looks_like_decision(screen)[0])

    def test_detects_confirmation_question_followed_by_if_yes(self):
        screen = (
            "I recommend the attachments table.\n\n"
            "Sound right? If yes, I'll present the full design in sections.\n\n"
            "Finished in 23s\n\n"
            "❯\n"
            "⏸ manual mode on · ? for shortcuts · ← for agents"
        )

        self.assertTrue(looks_like_decision(screen)[0])

    def test_detects_implicit_conditional_confirmation(self):
        screen = (
            "Section 5 of 5 — Config, failure modes, testing, and slicing\n\n"
            "That's the whole design. If it looks right, I'll write the spec, "
            "self-review, commit, and hand it to you for review before planning.\n\n"
            "Finished in 14s\n\n"
            "❯"
        )

        self.assertTrue(looks_like_decision(screen)[0])

    def test_ordinary_if_statement_is_not_a_confirmation(self):
        screen = "If the key is unset, uploads return 503.\n\nFinished.\n\n❯"

        self.assertFalse(looks_like_decision(screen)[0])

    def test_rate_limit_guidance_is_not_a_decision(self):
        screen = (
            "Wait a moment and then try this action again. If it keeps failing, "
            "continue with other tasks that don't require this action."
        )

        self.assertFalse(looks_like_decision(screen)[0])
        self.assertTrue(looks_like_decision("❯ Continue")[0])

    def test_detects_supported_language_decision_prompts(self):
        prompts = {
            "simplified_chinese_question": "这个设计看起来正确吗？",
            "traditional_chinese_question": "這個設計看起來正確嗎？",
            "simplified_chinese_selection": "请选择一个选项\nA. 继续\nB. 取消",
            "traditional_chinese_selection": "請選擇一個選項\nA. 繼續\nB. 取消",
            "simplified_chinese_action": "❯ 继续",
            "traditional_chinese_action": "❯ 繼續",
            "spanish_question": "¿Desea continuar con este diseño?",
            "spanish_selection": "Seleccione una opción\nA. Continuar\nB. Cancelar",
            "spanish_action": "❯ Continuar",
            "spanish_confirmation": "Si esto parece bien, escribiré el diseño.",
            "french": "Souhaitez-vous continuer",
            "german": "Möchten Sie fortfahren",
            "portuguese": "Deseja continuar",
            "japanese": "続行しますか",
            "korean": "계속하시겠습니까",
        }

        for language, screen in prompts.items():
            with self.subTest(language=language):
                self.assertTrue(looks_like_decision(screen)[0])

    def test_blocks_supported_language_password_prompts(self):
        prompts = {
            "simplified_chinese": "请输入密码：",
            "traditional_chinese": "請輸入密碼：",
            "spanish": "Introduzca la contraseña:",
            "french": "Mot de passe :",
            "german": "Passwort:",
            "portuguese": "Senha:",
            "japanese": "パスワード：",
            "korean": "비밀번호:",
        }

        for language, screen in prompts.items():
            with self.subTest(language=language):
                self.assertTrue(looks_like_password(screen))

    def test_shortcuts_footer_alone_is_not_a_decision_prompt(self):
        screen = "Finished.\n\n❯\n⏸ manual mode on · ? for shortcuts · ← for agents"

        self.assertFalse(looks_like_decision(screen)[0])

    def test_numbered_status_list_is_not_a_decision_prompt(self):
        screen = (
            "Where everything stands\n"
            "1. Phone in hand -> run the on-device checklist.\n"
            "2. gh auth login -> push branches and open PRs.\n"
            "3. The independent review stays queued.\n\n"
            "Crunched for 2m 54s - done\n\n"
            "❯\n"
            "auto mode on - for agents\n"
            '[project] 0:claude* 1:zsh- "task" 16:50 06-Sep-26'
        )

        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_selected_numbered_option_is_a_decision_prompt(self):
        screen = "Choose one\n❯ 1. Continue\n  2. Cancel"

        self.assertTrue(looks_like_decision(screen)[0])

    def test_unlisted_language_uses_structural_decision_signals(self):
        question = "هل تريد المتابعة؟"
        menu = "اختر خيارًا\n❯ 1. نعم\n  2. لا"

        self.assertTrue(looks_like_decision(question)[0])
        self.assertTrue(looks_like_decision(menu)[0])

    def test_interaction_surface_extracts_active_menu_from_complex_output(self):
        screen = (
            "Old transcript question?                                      70 + code\n"
            "● Running 1 shell command…                                    71 + code\n"
            "Bash command                                                  72 + code\n"
            "│ git status && npm test                                     73 + code\n"
            "Run shell command                                             74 + code\n"
            "Do you want to proceed?                                       75 + code\n"
            "❯ 1. Yes                                                      76 + code\n"
            "  2. No                                                       77 + code\n"
            "Esc to cancel · Tab to amend\n"
            "auto mode on · /diff to hide diff\n"
            '[project] 0:agent* 1:shell- "task" 10:15 07-Sep-26'
        )

        surface = interaction_surface(screen, 40)

        self.assertTrue(surface.startswith("Bash command"))
        self.assertIn("git status && npm test", surface)
        self.assertIn("❯ 1. Yes", surface)
        self.assertNotIn("Old transcript question", surface)
        self.assertNotIn("auto mode on", surface)

    def test_interaction_surface_extracts_lettered_product_choice(self):
        screen = (
            "B locked: every feature is available free.\n\n"
            "Next question - payment rails:\n\n"
            "- A. Apple IAP only at launch\n"
            "- B. IAP + Stripe on the web\n"
            "- C. Defer the payment processor\n\n"
            "My lean: C, because entitlements are the dependency.\n\n"
            "✻ Brewed for 20s · done 4:59 AM\n\n"
            "5 tasks (0 done, 1 in progress, 4 open)\n"
            "◼ Lingo brainstorm: clarifying questions\n"
            "❯\n"
            "auto mode on · for agents"
        )

        surface = interaction_surface(screen, 40)

        self.assertTrue(looks_like_decision(screen, 40)[0])
        self.assertTrue(surface.startswith("Next question"))
        self.assertIn("- C. Defer the payment processor", surface)
        self.assertIn("My lean: C", surface)
        self.assertNotIn("5 tasks", surface)
        self.assertNotIn("auto mode on", surface)

    def test_plain_lettered_reference_list_is_not_a_decision(self):
        screen = (
            "Supported formats:\n"
            "A. JSON\n"
            "B. YAML\n"
            "Build completed successfully."
        )

        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_later_user_input_supersedes_old_lettered_choice(self):
        screen = (
            "Next question - choose one:\n"
            "A. First\n"
            "B. Second\n"
            "C. Third\n"
            "❯ B\n"
            "Implemented the second approach.\n"
            "❯\n"
            "auto mode on · for agents"
        )

        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_new_empty_input_makes_older_menu_transcript_only(self):
        screen = (
            "Bash command\n"
            "dangerous-old-command\n"
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "2. No\n"
            "Esc to cancel\n"
            "❯ inspect the result\n"
            "Inspection completed with no action required.\n"
            "❯\n"
            "auto mode on · for agents"
        )

        surface = interaction_surface(screen, 40)

        self.assertEqual(
            surface,
            "Inspection completed with no action required.\n❯",
        )
        self.assertFalse(looks_like_decision(screen, 40)[0])

    def test_configured_patterns_extend_unknown_languages(self):
        decision = (re.compile(r"autoriser maintenant", re.I),)
        password = (re.compile(r"kodeord\s*:$", re.I),)

        self.assertTrue(
            looks_like_decision(
                "Autoriser maintenant", extra_patterns=decision
            )[0]
        )
        self.assertTrue(
            looks_like_password("Kodeord:", extra_patterns=password)
        )

    def test_pager_footers_are_passive_not_decisions(self):
        for footer in ("(END)", "-- More --", "(q to quit)"):
            with self.subTest(footer=footer):
                screen = f"diff --git a/file b/file\n+new line\n{footer}"
                self.assertTrue(looks_like_pager(screen))
                self.assertFalse(looks_like_decision(screen)[0])

    def test_pager_detection_ignores_tmux_status_line(self):
        screen = (
            "diff --git a/file b/file\n"
            "+new line\n"
            "(END)\n"
            '[project] 0:shell- 1:git* "host" 23:03 05-Sep-26'
        )

        self.assertTrue(looks_like_pager(screen))
        self.assertFalse(looks_like_decision(screen)[0])

    def test_tmux_padding_does_not_hide_password_prompt(self):
        screen = (
            "Password:\n"
            + ("\n" * 20)
            + '[session_a]0:claude* 1:zsh- "task" 00:18 25-Aug-26'
        )

        self.assertTrue(looks_like_password(screen))

    def test_detects_auto_mode_model_failures(self):
        screens = (
            (
                "Initializing\u2026\n"
                "Error: claude-opus-5 is temporarily unavailable (rate-limited), "
                "so auto mode cannot determine the safety of Agent right now."
            ),
            "agent denied by auto mode \u00b7 Classifier unavailable",
            "Bash denied by auto mode: model overloaded",
            "Tool use denied by auto mode: classifier failed",
        )

        for screen in screens:
            with self.subTest(screen=screen):
                self.assertTrue(looks_like_auto_mode_failure(screen))
        self.assertFalse(looks_like_auto_mode_failure("Model unavailable"))
        self.assertFalse(looks_like_auto_mode_failure("Initializing\u2026"))

    def test_new_decision_supersedes_stale_auto_mode_rate_limit(self):
        screen = (
            "Error: claude-opus-5 is temporarily unavailable (rate-limited), so "
            "auto mode cannot determine the safety of Agent right now.\n\n"
            "Tool use\n"
            "Agent(Documentation task)\n"
            "Do you want to proceed?\n"
            "1. Yes\n"
            "2. Yes, and don't ask again for Agent commands in /home/user/Dev/app\n"
            "3. No"
        )

        self.assertFalse(looks_like_auto_mode_failure(screen))

    def test_detects_classifier_blocked_retry_offers(self):
        screens = (
            'The classifier is blocking every execution again. Say "retry" when '
            "you'd rather I run it.",
            "Still classifier-blocked on my side. The command is ready whenever "
            "you are - or another 'retry' in a bit.",
            "分类器正在阻止所有执行。请回复“重试”让我再次运行。",
            "分类器仍在阻止执行，稍后再次重试即可。",
            'El clasificador está bloqueando toda ejecución. Escribe "reintentar" '
            "para que lo ejecute.",
            "El clasificador sigue bloqueando la ejecución; u otro reintento en un rato.",
        )

        for screen in screens:
            with self.subTest(screen=screen):
                self.assertTrue(looks_like_classifier_retry_offer(screen))

    def test_classifier_history_without_retry_offer_is_not_recovery(self):
        screens = (
            "The dispatch classifier never recovered; I retry on every opportunity.",
            'Say "retry" to run the normal test again.',
            "The classifier is unavailable, so continue with read-only work.",
            "The classifier was unavailable earlier. Another retry later passed.",
            "分类器之前不可用，但再次重试已经成功。",
            "El clasificador falló antes; otro reintento terminó correctamente.",
        )

        for screen in screens:
            with self.subTest(screen=screen):
                self.assertFalse(looks_like_classifier_retry_offer(screen))


if __name__ == "__main__":
    unittest.main()
