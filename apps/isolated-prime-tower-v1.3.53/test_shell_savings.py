import unittest
from collections import Counter
import isolated_prime_tower as tower
from material_schedule import plan_areas
from brim_geometry import make_gussets

class ShellSavingsTests(unittest.TestCase):
 def test_only_shell_tool_of_material_has_no_internal_area(self):
  areas,rows=plan_areas({.2:[0,1],.4:[0,1]},{1:'PETG',2:'PLA'},1,.4)
  self.assertEqual(['PLA'],[a['material'] for a in areas])
  self.assertEqual([.4],[a['height'] for a in areas])
  self.assertNotIn(0,rows[-1]['tools'])
 def test_shell_can_maintain_another_tools_same_type_area(self):
  a,r=plan_areas({.2:[0,1,2],.4:[0,2],.6:[1,2],.8:[0,2]},{1:'PLA',2:'PLA',3:'PETG'},1,.8)
  i=next(i for i,x in enumerate(a) if x['material']=='PLA')
  self.assertEqual([1,0,1,None],[x['tools'][i] for x in r])
  self.assertEqual(.6,a[i]['height'])
 def test_gusset_cutoff_is_strictly_below_thirty(self):
  for span,expected in [(29.9,1),(30.,2),(30.1,2)]:
   frame,_=tower.geometry(2,40,span-1.6,5,20,2)
   fins,details=make_gussets(frame,5,.6,40,span,41.6)
   counts=Counter(g['side'] for g in details)
   self.assertEqual(expected,counts['front']);self.assertEqual(expected,counts['back'])
   self.assertEqual(2,counts['left']);self.assertEqual(2,counts['right'])
   self.assertTrue(all(g['thickness']==1.2 for g in details))
