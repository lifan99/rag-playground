"""A split is audited by source families and question variants, without answer labels."""
import json
import tempfile
import unittest
from pathlib import Path

from evaluation.overfit_review import audit


def case(ident, family, template, question, **extra):
    return dict(id=ident, families=[family], template=template, question=question, **extra)


class ReviewTests(unittest.TestCase):
    def check(self, dev, hold):
        with tempfile.TemporaryDirectory() as root:
            paths = [Path(root)/part for part in ('dev.jsonl', 'hold.jsonl')]
            for path, cases in zip(paths, (dev, hold)):
                path.write_text(''.join(json.dumps(row) + '\n' for row in cases),encoding='utf-8')
            return audit(*paths)

    def test_reports_cross_group_leakage_without_disclosing_queries(self):
        dev = case('old', 'family-a', 'setup', '如何安装新的控制器？')
        hold = [
            case('a','family-b','reset','在哪里复位？') | {'families':['family-b','ＦＡＭＩＬＹ-Ａ']},
            case('b','family-c','SETUP','Can you explain initialization?'),
            case('c','family-d','other',' 如何安装 新的控制器? '),
            case('old','family-e','else','private words'),
            case('seen','family-f','fresh','需要几根电缆？',seen=True),
        ]
        result = self.check([dev],hold)
        self.assertEqual(result['holdout'],5)
        self.assertEqual(result['flagged'],5)
        self.assertEqual(set(result['counts']),{'id','family','template','question','seen'})
        self.assertNotIn('private words',json.dumps(result))
        self.assertNotIn('family-b',json.dumps(result))

    def test_identifier_alias_and_near_duplicates_are_review_signals(self):
        dev = [case('1','a','switch','如何将 MX-734 的状态面板切换为检修模式'),
               case('2','b','fault','在维修控制器时如何判断指示灯闪烁次数和蜂鸣器提示是否对应同一模块')]
        hold = [case('3','c','unknown','如何将 TP/608 的状态面板切换为检修模式？'),
                case('4','d','indicator','在维修控制器时如何判断指示灯闪烁次数和蜂鸣器提示是否对应同一模块呢？'),
                case('5','e','network','如何连接局域网')]
        result = self.check(dev,hold)
        self.assertEqual(result['flagged'],2)
        self.assertEqual(result['counts'],{'pattern':1,'similar':1})
        self.assertEqual(self.check(dev,hold[-1:])['flagged'],0)

    def test_bad_or_empty_rows_are_not_silently_dropped(self):
        row = case('a','docs','power','Can I power it off?')
        for rows in ([],[row,row],[row | {'families':[]}],[row | {'template':''}],
                     [row | {'question':None}], [row | {'seen':'false'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.check([row],rows)
