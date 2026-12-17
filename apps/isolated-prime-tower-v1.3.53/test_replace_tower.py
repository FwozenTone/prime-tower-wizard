from unittest.mock import patch
import unittest,zipfile
import test_multiplate as multi
import isolated_prime_tower as ipt
import tower_wizard as wizard
from test_generation_fixture import generate_fixture

class ReplacementTests(unittest.TestCase):
 setUp=multi.MultiPlateTests.setUp
 tearDown=multi.MultiPlateTests.tearDown
 fixture=multi.MultiPlateTests.fixture
 project=multi.MultiPlateTests.project
 write=multi.MultiPlateTests.write
 reference=multi.MultiPlateTests.reference
 def test_batch_keeps_unselected_and_failed_replacements(self):
  source,_=self.project()
  for n in (1,2,3):
   out=self.folder/f'old{n}.3mf'
   generate_fixture(ipt.Project(source,n),out,filaments=[n,4],width=30)
   source=out
  before=source.read_bytes();w=wizard.Workflow()
  def sliced(path,tag):
   self.assertFalse(wizard.plates(path)[w.plate-1]['has_tower'])
   if w.plate==2:raise ipt.TowerError('expected slice failure')
   return self.reference(w.plate)
  with patch.object(wizard,'save_orca',return_value='orca'),patch.object(wizard,'save_source_folder'),patch.object(w,'slice',side_effect=sliced):
   w.automatic(dict(source=str(source),plates=[1,2],open_after=False,plate_options={'1':dict(frame_slot=4,width=24),'2':dict(frame_slot=4,width=25)}))
  self.assertEqual(before,source.read_bytes())
  self.assertEqual([24,30,30],[ipt.load_manifest(w.output,i)['width'] for i in (1,2,3)])
  with zipfile.ZipFile(w.output) as z:
   cfg=ipt.ET.fromstring(z.read(ipt.MODEL_SETTINGS))
   self.assertEqual(3,sum(ipt.metadata(o).get('name','').startswith('IPT_ASSEMBLY') for o in cfg.findall('object')))
   self.assertEqual(3,z.read('Metadata/layer_heights_profile.txt').count(b'object_id='))
 def test_resaved_no_manifest(self):
  source,_=self.project();out=self.folder/'old.3mf'
  generate_fixture(ipt.Project(source,2),out,filaments=[2,4])
  with zipfile.ZipFile(out) as z:files={n:z.read(n) for n in z.namelist() if n!=ipt.MANIFEST}
  saved=self.folder/'saved.3mf';self.write(saved,files)
  clean=ipt.without_tower(saved,2,self.folder/'clean.3mf')
  self.assertFalse(wizard.plates(clean)[1]['has_tower'])
  self.assertEqual(3,len(ipt.Project(clean,2).build.findall(ipt.Q('item'))))
