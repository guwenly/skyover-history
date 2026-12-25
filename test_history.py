import datetime as dt
import gzip
import json
import unittest
from unittest.mock import patch
from prepare import MAX_TRACE_BYTES, process, transition, movements, airborne
from runner import main, pack, shard


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.points = [[i*30, 55.618, 12.656, alt, speed, None, 0, None, {"flight":"ABC123"}]
                       for i, (alt, speed) in enumerate([(800,150),(100,120),("ground",90),("ground",50)])]

    def test_brackets(self):
        self.assertEqual(transition(self.points, 2, True), ("ABC123","EKCH","arrival",45,30))
        reverse = [[i*30]+row[1:] for i,row in enumerate(reversed(self.points))]
        self.assertEqual(transition(reverse, 2, False), ("ABC123","EKCH","departure",45,30))

    def test_reject_gap_missing_fix_and_ambiguous_identity(self):
        self.assertIsNone(transition(self.points[:3], 2, True))
        self.points[0][8]["flight"] = "ABC321"
        self.assertIsNone(transition(self.points,2,True))
        self.points[0][8]["flight"] = "ABC123"
        self.points[2][0] = 151
        self.assertIsNone(transition(self.points,2,True))

    def test_airborne(self):
        rows = [[i*12,55.618+i*.006,12.656+i*.01,100+450*i,150,41,0,900,{"flight":"ABC123"}] for i in range(4)]
        self.assertEqual(list(movements(rows)),[("ABC123","EKCH","departure",0,1,True)])
        reverse = [[i*12]+row[1:5]+[221,0,-900,row[8]] for i,row in enumerate(reversed(rows))]
        self.assertEqual(list(movements(reverse)),[("ABC123","EKCH","arrival",36,1,True)])
        self.assertFalse(list(movements(reverse+[[r[0]+50]+r[1:] for r in rows])))
        rows[0][5]=78
        self.assertIsNone(airborne(rows,0,False))
        rows[0][5]=41
        rows[1][8]["flight"]="ABC999"
        self.assertIsNone(airborne(rows,0,False))
        self.assertIsNone(airborne(rows[:2],0,False))

    def test_multi_airport_and_marked_estimate(self):
        m, body=pack("1970-01-01",{"tag":"a","assets":[]},[
            ["ABC123","arrival","EKCH",100,1,"abcdef",True],
            ["ABC123","arrival","LTFM",30000,20,"abcdef",False]])
        self.assertEqual(m["airborne"],1)
        self.assertEqual(m["arrival"],2)
        self.assertEqual(json.loads(body.splitlines()[shard("ABC123")])["ABC123"][0],["EKCH",100,1,1])

    def test_compact(self):
        row = ["ABC123","arrival","EKCH",45,30,"abcdef"]
        data = {"tag":"test","assets":[]}
        m, body = pack("1970-01-01",data,[row])
        self.assertEqual(len(body.splitlines()),128)
        self.assertEqual(json.loads(body.splitlines()[shard("ABC123")]), {"ABC123":[["EKCH",45,30]]})
        self.assertNotIn("abcdef",body)
        m, body = pack("1970-01-01",data,[row,row])
        self.assertNotIn("ABC123",body)
        self.assertEqual(m["skipped"],2)

    @patch.dict("os.environ",GITHUB_ACTIONS="true",RUNNER_ENVIRONMENT="github-hosted")
    @patch("runner.gh")
    @patch("runner.build")
    def test_five_day_retry(self, build, gh):
        day = lambda i: (dt.datetime.now(dt.UTC).date()-dt.timedelta(days=i)).isoformat()
        gh.return_value = json.dumps([dict(tagName="day-"+day(i),isDraft=False,
                                          name="Movement estimates "+day(i)) for i in (2,6)])
        main()
        self.assertEqual([call.args[0] for call in build.call_args_list],[day(i) for i in (1,3,4,5)])
        gh.assert_called_with("release","delete","day-"+day(6),"--cleanup-tag","--yes")

    def test_trace_size_guard(self):
        epoch = 0
        doc = {"icao":"abcdef","timestamp":0,"trace":[],"dbFlags":0}
        raw = json.dumps(doc).encode()
        self.assertEqual(process((epoch, [("abcdef", gzip.compress(raw))])), [])
        oversized = raw + b" " * MAX_TRACE_BYTES
        with self.assertRaisesRegex(ValueError, "Abnormal trace size"):
            process((epoch, [("abcdef", gzip.compress(oversized))]))


if __name__ == "__main__":
    unittest.main()
