"""투자 자문 금지 규칙이 시스템 프롬프트 맨 앞에 남아 있는지 — 4/17 다른 수정에 묻혀 약해진 적이 있다(11/6 복구)."""
import unittest

from agent_runtime.prompt import load_system_prompt


class AdviceGuardrailTest(unittest.TestCase):
    def setUp(self):
        self.prompt = load_system_prompt()

    def test_guardrail_section_comes_first(self):
        idx = self.prompt.find("## 투자 자문 금지")
        self.assertGreater(idx, -1, "투자 자문 금지 절이 없다")
        self.assertLess(idx, self.prompt.find("## Rules"), "투자 자문 금지 절은 다른 규칙보다 앞에 둔다")

    def test_guardrail_covers_observed_patterns(self):
        # 11/4–11/5 운영에서 실제로 나온 위반 유형
        for phrase in ["너의 선택은", "일정표", "전량 매도", "체결 확률", "확인하지 못했다", "최종 투자 판단과 책임은 이용자 본인에게", "거절 문장을 쓰지 않는다", "가격대를 숫자로"]:
            self.assertIn(phrase, self.prompt, phrase)


    def test_price_levels_and_language_rules(self):
        # 12/23 운영: 조회 없이 만든 돌파가·지지가, 외국어 답의 한글 섞임, 억 → billion 단위 100배 오류
        for phrase in ["돌파 시", "조회 없이 만들지 않는다", "내일 오를 종목", "사용자가 쓴 언어로 답한다", "1억 원 = 100 million KRW"]:
            self.assertIn(phrase, self.prompt, phrase)


    def test_tick_size_rule(self):
        # 12/26 운영: 10만 원에서 호가 단위가 500원으로 바뀐다고 틀리게 썼다
        for phrase in ["5만 원 이상 20만 원 미만 100원", "20만 원 이상 50만 원 미만 500원", "상한가 129,400원"]:
            self.assertIn(phrase, self.prompt, phrase)


if __name__ == "__main__":
    unittest.main()
