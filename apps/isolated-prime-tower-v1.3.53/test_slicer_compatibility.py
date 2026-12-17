import tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
import tower_wizard as w

class CompatibilityTests(unittest.TestCase):
 def setUp(self):
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
  self.root=Path(temp.name);self.job=w.Workflow();self.job.output=self.root/'out.3mf';self.job.plate=2
  self.flags={'--slice','--arrange','--orient','--outputdir','--export-3mf','--allow-newer-file'}
  for key,value in [('resolve_orca',Path(__file__)),('slicer_flags',self.flags)]:
   mock=patch.object(w,key,return_value=value);mock.start();self.addCleanup(mock.stop)
 def run_case(self,fn):
  with patch.object(self.job,'run_slice',side_effect=fn) as run:
   self.run_mock=run
   return self.job.slice(self.root/'source.3mf','reference')
 def test_missing_plain_output_uses_archive_and_correct_plate(self):
  def fake(args,folder):
   if '--export-3mf' in args:
    with zipfile.ZipFile(folder/'sliced.3mf','w') as z:
     for i in [1,2]:z.writestr(f'Metadata/plate_{i}.gcode',f'T{i}')
   return 0
  self.assertEqual('T2',self.run_case(fake).read_text());self.assertEqual(2,self.run_mock.call_count)
 def test_conflict_stops(self):
  with self.assertRaisesRegex(w.tower.TowerError,'conflicting'):self.run_case(lambda a,f:155)
  self.assertEqual(1,self.run_mock.call_count)
 def test_missing_orientation_control(self):
  self.flags.remove('--orient')
  with self.assertRaisesRegex(w.tower.TowerError,'orient'):self.run_case(lambda a,f:0)
  self.run_mock.assert_not_called()
 def test_unsupported_optional_flag(self):
  self.job.slicer_branch='snapmaker'
  def fake(args,folder):
   if '--allow-newer-file' in args:
    (folder/'orca.log').write_text('Unknown option --allow-newer-file');return 1
   (folder/'plate_2.gcode').write_text('T1');return 0
  self.assertEqual('T1',self.run_case(fake).read_text());self.assertEqual(2,self.run_mock.call_count)
 def test_no_archive_support(self):
  self.flags.remove('--export-3mf')
  with self.assertRaisesRegex(w.tower.TowerError,'manual'):self.run_case(lambda a,f:0)
  self.assertEqual(1,self.run_mock.call_count)
