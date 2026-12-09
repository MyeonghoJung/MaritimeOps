import unittest
from datetime import date
from src.rag_engine import TableAwareRAGEngine


def record(number, source, page, text):
    return {'chunk_id':str(number).zfill(64), 'content':text,
            'metadata':{'source':source,'page':page,'type':'text','document_status':'UNVERIFIED'}}


class PageContextContract(unittest.TestCase):
    def test_split_passage_keeps_same_page_heading_without_modifying_original(self):
        engine = TableAwareRAGEngine.__new__(TableAwareRAGEngine)
        engine.mode = 'bm25'
        engine._reference_date = date.today()
        engine._doc_quality = {}
        engine.manifest = {'generation_id':'a'*64}
        heading = '8 편 방화 및 소화\n부록8-9 화물선에 대한 추가 요건\n8 편 부록8-9'
        source = '선급 및 강선규칙_통합본 2025.pdf'
        rows = [record(1,source,169,heading+'\n적용 범위를 설명한다.'),
                record(2,source,169,'시험용 탐지기 설치 요구사항을 설명한다.'),
                record(3,'다른 규칙.pdf',169,'별도 문서의 내용이다.'),
                record(4,source,170,'다음 쪽의 다른 내용이다.'),
                record(5,source,1,'탐지기 ········ 23\n비상전원 ········ 15')]
        engine.records = {row['chunk_id']:row for row in rows}
        engine._build_metadata_sets()
        result = engine._hit(rows[1]['chunk_id'],{},1)
        self.assertEqual(result['content'], rows[1]['content'])
        self.assertEqual(result['page_heading'], heading)
        self.assertEqual(engine._hit(rows[2]['chunk_id'],{},2)['page_heading'],'')
        self.assertEqual(engine._hit(rows[3]['chunk_id'],{},3)['page_heading'],'')
        self.assertIn(rows[4]['chunk_id'],engine._navigation_chunks)
        self.assertNotIn(rows[1]['chunk_id'],engine._navigation_chunks)


if __name__ == '__main__':
    unittest.main()
