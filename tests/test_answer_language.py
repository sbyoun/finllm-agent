import json
import types
import unittest

from agent_runtime.answer_language import hangul_segments, is_foreign_question, translate_leftover_korean


class FakeLLM:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.calls = reply, fail, 0

    def completion(self, messages, tools=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        self.last = messages[-1]["content"]
        return types.SimpleNamespace(message=types.SimpleNamespace(content=self.reply))


PT = "Liste as ações que podem subir a partir de amanhã"
ANSWER = (
    "Não é possível prever quais ações vão subir amanhã; abaixo estão os fatos observados no último pregão.\n\n"
    "Dados da 한국거래소 em 22/12.\n\n"
    "| Ação | Fechamento |\n| --- | --- |\n| 현대모비스 (012330) | 450.500 KRW |\n| 기아 (000270) | 107.000 KRW |\n\n"
    "Veja [모멘텀 전략의 청구서](https://app.foldalpha.com/research/momentum-crash-invoice).\n\n"
    "위 가격·시나리오는 데이터에 기반한 참고 자료이며 매매 권유가 아닙니다."
)


class ForeignQuestionTest(unittest.TestCase):
    def test_detects_sentences_not_short_queries(self):
        self.assertTrue(is_foreign_question(PT))
        self.assertTrue(is_foreign_question("Which Korean stocks did foreigners buy most?"))
        self.assertTrue(is_foreign_question("サムスン電子の外国人売買動向を教えて"))
        for q in ["NVDA", "samsung electronics", "005930", "삼성전자 PER 알려줘", "PER이 뭐야"]:
            self.assertFalse(is_foreign_question(q), q)

    def test_korean_answer_is_left_alone(self):
        ko = "질문을 처리하는 중 오류가 발생했습니다. 조건이나 대상을 조금 더 구체적으로 알려 주세요."
        llm = FakeLLM("[]")
        out, note = translate_leftover_korean(llm, question=PT, answer=ko)
        self.assertEqual((out, note, llm.calls), (ko, "answer-language:skipped:korean-answer", 0))


class TranslateTest(unittest.TestCase):
    def test_replaces_only_korean_fragments(self):
        segs = hangul_segments(ANSWER)
        self.assertEqual(segs[0], "한국거래소")
        self.assertEqual(len(segs), 5)
        self.assertIn("현대모비스", segs)
        table = {"한국거래소": "Korea Exchange", "현대모비스": "Hyundai Mobis", "기아": "Kia", "모멘텀 전략의 청구서": "A conta da estratégia de momentum"}
        llm = FakeLLM(json.dumps([table.get(s, "Os preços acima são material de referência") for s in segs]))
        out, note = translate_leftover_korean(llm, question=PT, answer=ANSWER)
        self.assertEqual(llm.calls, 1)
        self.assertNotRegex(out, "[가-힣]")
        self.assertIn("| Hyundai Mobis (012330) | 450.500 KRW |", out)
        self.assertIn("(https://app.foldalpha.com/research/momentum-crash-invoice)", out)
        self.assertTrue(note.startswith("answer-language:translated:"))

    def test_no_call_when_not_needed(self):
        llm = FakeLLM("[]")
        self.assertEqual(translate_leftover_korean(llm, question="삼성전자 수급", answer=ANSWER), (ANSWER, ""))
        self.assertEqual(translate_leftover_korean(llm, question=PT, answer="Tudo em português."), ("Tudo em português.", ""))
        self.assertEqual(translate_leftover_korean(llm, question="NVDA", answer=ANSWER), (ANSWER, ""))
        self.assertEqual(llm.calls, 0)

    def test_keeps_original_on_bad_response_or_error(self):
        for llm in [FakeLLM("not json"), FakeLLM('["only one"]'), FakeLLM(fail=True)]:
            out, note = translate_leftover_korean(llm, question=PT, answer=ANSWER)
            self.assertEqual(out, ANSWER)
            self.assertTrue(note.startswith("answer-language:"), note)

    def test_korean_in_url_untouched(self):
        a = "Veja [link](https://example.com/뉴스/1) e 삼성전자."
        llm = FakeLLM('["Samsung Electronics"]')
        out, _ = translate_leftover_korean(llm, question=PT, answer=a)
        self.assertEqual(out, "Veja [link](https://example.com/뉴스/1) e Samsung Electronics.")


if __name__ == "__main__":
    unittest.main()
