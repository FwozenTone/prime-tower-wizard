import math,unittest
from collections import Counter
from material_schedule import plan_areas
from frame_schedule import clip_convex,split_frame
import isolated_prime_tower as tower
from brim_geometry import make_gussets,make_brim

class FrameDonorTests(unittest.TestCase):
 def test_preferred_active_donor_and_fallback_for_any_material(self):
  for kind in ('PLA','PETG','ABS','ASA','NYLON','PPS'):
   mats={1:kind,2:kind,3:'OTHER'}
   _,rows=plan_areas({.2:[0,1,2],.4:[1,2],.6:[2],.8:[0,2]},mats,1,.8)
   self.assertEqual([0,1,0,0],[r['frame_tool'] for r in rows])
   for row in rows:self.assertEqual(kind,mats[row['frame_tool']+1])
 def test_all_same_material_avoids_idle_shell_tool_pickup(self):
  _,rows=plan_areas({.2:[0],.4:[1],.6:[2],.8:[1]},{1:'PLA',2:'PLA',3:'PLA'},1,.8)
  self.assertEqual([0,1,2,1],[r['frame_tool'] for r in rows])
  for row in rows:self.assertLessEqual(set(t for t in row['tools'] if t is not None)|{row['frame_tool']},set(row['reference_tools']))
 def volume(self,triangles):
  return sum(a[0]*(b[1]*c[2]-b[2]*c[1])+a[1]*(b[2]*c[0]-b[0]*c[2])+a[2]*(b[0]*c[1]-b[1]*c[0]) for a,b,c in triangles)/6
 def test_gusset_slabs_closed_and_volume_preserved(self):
  frame,_=tower.geometry(1,10,20,5,9,1)
  fins,_=make_gussets(frame,5,.6,10,21.6,10.6)
  zs=[0,.2,.4,.6,1.27,5.33,10]
  for offset in range(0,len(fins),8):
   fin=fins[offset:offset+8];parts=[clip_convex(fin,a,b) for a,b in zip(zs,zs[1:])]
   self.assertAlmostEqual(self.volume(fin),sum(self.volume(p) for p in parts),places=8)
   for part in parts:
    if not part:continue
    self.assertGreater(self.volume(part),0)
    def point(p):return tuple(round(v,9) for v in p)
    edges=Counter(tuple(sorted((point(a),point(b)))) for tri in part for a,b in zip(tri,tri[1:]+tri[:1]) if point(a)!=point(b))
    self.assertTrue(all(n==2 for n in edges.values()),edges)
 def test_shell_brim_and_gussets_follow_same_donor_slabs(self):
  frame,_=tower.geometry(1,2,20,5,9,1);brim=make_brim(frame,5,.6);fins,_=make_gussets(frame,5,.6,2,21.6,10.6)
  rows=[{'frame_tool':t,'min_z':lo,'max_z':hi} for t,lo,hi in ((0,0,.2),(1,.2,.4),(0,.4,.6),(1,.6,2))]
  meshes=split_frame(frame,brim,fins,2,.6,rows)
  self.assertEqual({1,2},set(meshes))
  self.assertAlmostEqual(self.volume(frame+brim+fins),sum(self.volume(ts) for ts in meshes.values()),places=7)
  self.assertAlmostEqual(.6,max(p[2] for tri in meshes[1] for p in tri))

 def test_audit_allows_donor_brim_to_join_only_its_own_area(self):
  import tempfile
  from pathlib import Path
  m={'lanes':[{'tool':0,'bounds':[1,1,31,5]}],'used_filament_slots':[1,2],
     'frame_tool':1,'tower_bounds':[0,0,40,20],'tower_height':.2,'brim_width':5,
     'first_layer_height':.2,'brim_height':.2,'brim_geometry':True,
     'layer_schedule':[{'z':.2,'tools':[0],'frame_tool':0,'reference_tools':[0]}]}
  code='G90\nM83\n;Z:.2\nG0 Z.2\nT0\n;TYPE:Brim\nG0 X-2 Y-2\nG1 X2 Y2 E3\n;TYPE:Outer wall\nG1 X20 Y2 E3\nG0 X100 Y100\nG1 X110 E1\n'
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'test.gcode';p.write_text(code)
   r=tower.audit(p,m);self.assertTrue(r['passed'],r)
   m['layer_schedule'][0]['tools']=[1]
   self.assertFalse(tower.audit(p,m)['passed'])
   m['layer_schedule'][0].update(tools=[0],frame_tool=1)
   self.assertFalse(tower.audit(p,m)['passed'])
