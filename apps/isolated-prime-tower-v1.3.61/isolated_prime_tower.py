#!/usr/bin/env python3
"""Isolated Prime Tower companion extension for OrcaSlicer 2.4.2.

Generates ordinary, filament-assigned objects in a COPY of a saved Orca project.
It is not a native plugin or a replacement for Orca's tool-change scheduler.
The audit command verifies exported G-code rather than rewriting machine commands.
Python 3.10+; generated brims use Shapely.
"""
from __future__ import annotations
import argparse, copy, json, math, os, posixpath, re, sys, tempfile, zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'
REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
ET.register_namespace('', CORE)
ET.register_namespace('p', PROD)
ET.register_namespace('BambuStudio', 'http://schemas.bambulab.com/package/2021')
Q = lambda s: '{'+CORE+'}'+s
PREFIX = 'IPT_'
WALL = .8
LANE = 8.8
LONG = 30.
MAX_TOOLS = 12
MANIFEST = 'Metadata/isolated_prime_tower.json'
MODEL = '3D/3dmodel.model'
SETTINGS = 'Metadata/project_settings.config'
MODEL_SETTINGS = 'Metadata/model_settings.config'
FEATURE_KEYS = ('outer_wall_filament_id','inner_wall_filament_id',
                'sparse_infill_filament_id','internal_solid_filament_id',
                'top_surface_filament_id','bottom_surface_filament_id')
class TowerError(ValueError): pass

def material_key(value):
    # Keep blends/additives distinct; only normalize spelling of plain nylon.
    key=str(value).strip().upper()
    return 'PA' if key=='NYLON' else key

def rigid_material(value):
    key=material_key(value)
    if any(word in key for word in ('SUPPORT','PVA','BVOH','HIPS','TPU','TPE','SOLUBLE')):return False
    return any(key==base or key.startswith(base+'-') or key.startswith(base+' ') for base in ('PLA','PETG','ASA','ABS','PA','PA6','PA12','PA66','PPS','PC','PEEK','PEI'))

def choose_frame(order,materials,override=None):
    candidates=[s for s in order if rigid_material(materials[s])]
    if override:
        if override not in candidates:raise TowerError('Frame slot must be a used rigid build material, not a dedicated support or flexible filament.')
        return override
    if not candidates:raise TowerError('No recognized rigid build material for the frame. Set an accurate filament type in the original 3MF.')
    # Deterministic preference, not a measured material-strength claim.
    preference=('PPS','PEEK','PEI','PC','ASA','ABS','PETG','PLA','PA')
    return min(candidates,key=lambda s:(next((i for i,k in enumerate(preference) if materials[s].startswith(k)),99),s))

def convex_outline(points):
    points=sorted(set(points))
    if len(points)<3:return points
    def cross(a,b,c):return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
    sides=[]
    for seq in (points,reversed(points)):
        side=[]
        for point in seq:
            while len(side)>1 and cross(side[-2],side[-1],point)<=0:side.pop()
            side.append(point)
        sides.append(side[:-1])
    return sides[0]+sides[1]

class ReferenceLayers(dict):
    def __init__(self):
        super().__init__();self.pickup_layers=[];self.support_tools=set();self.extrusion_bounds={};self.first_layer_paths=[];self.layer_hulls={}


def reference_layers(path,allowed):
    """Read deposited model/support tools, excluding tower and bed auxiliaries."""
    layers=ReferenceLayers();layer=None;tool=None;feature=None;relative=False;absolute_xyz=True;e=0.;xy=None;pickup=False;last_print_tool=None
    hull_points=[]
    skipped={'prime tower','wipe tower','skirt','brim','skirt/brim','custom'}
    with open(path,encoding='utf-8') as stream:
        for lineno,line in enumerate(stream,1):
            if re.match(r'\s*;\s*Z\s*:',line,re.IGNORECASE):
                if layer is not None and hull_points:
                    layers.layer_hulls[layer]=convex_outline(layers.layer_hulls.get(layer,[])+hull_points);hull_points=[]
                layer=round(float(line.split(':',1)[1]),5)
                if not math.isfinite(layer) or layer<=0:raise TowerError('Invalid reference layer Z.')
                # Feature tags describe modal state and need not repeat at a
                # layer boundary when the extrusion role has not changed.
                layers.setdefault(layer,[])
            for label in ('WIDTH','HEIGHT'):
                measure=re.match(r'\s*;\s*'+label+r'\s*:\s*([0-9.]+)',line)
                if measure:
                    if label=='WIDTH':path_width=float(measure[1])
                    else:path_height=float(measure[1])
            tag=re.match(r'\s*;\s*(?:FEATURE|TYPE)\s*:\s*(.*?)\s*$',line,re.IGNORECASE)
            if tag:feature=tag[1].lower()
            for label in ('WIDTH','HEIGHT'):
                measure=re.match(r'\s*;\s*'+label+r'\s*:\s*([0-9.]+)',line)
                if measure:
                    if label=='WIDTH':path_width=float(measure[1])
                    else:path_height=float(measure[1])
            tag=re.match(r'\s*;\s*(?:FEATURE|TYPE)\s*:\s*(.*?)\s*$',line,re.IGNORECASE)
            if tag:feature=tag[1].lower()
            code=line.split(';',1)[0].strip()
            if not code:continue
            match=re.fullmatch(r'T(\d+)',code)
            if match:
                new=int(match[1]);pickup=pickup or new!=tool;tool=new;continue
            cmd=code.split()[0]
            if cmd=='M83':relative=True;continue
            if cmd=='M82':relative=False;continue
            if cmd=='G90':absolute_xyz=True;continue
            if cmd=='G91':absolute_xyz=False;continue
            args={k:float(v) for k,v in re.findall(r'([XYE])\s*(-?(?:\d+(?:\.\d*)?|\.\d+))',code)}
            if cmd in ('G2','G3'):
                if 'E' in args:raise TowerError('Reference requires extrusion arc fitting off.')
                cmd='G0' # Non-extruding arc travel, including Snapmaker spiral Z lifts.
            if cmd=='G92':
                if 'X' in args or 'Y' in args:raise TowerError('Reference XY resets are unsupported.')
                e=args.get('E',e);continue
            if cmd not in ('G0','G1'):continue
            if not absolute_xyz and ('X' in args or 'Y' in args):raise TowerError('Reference requires absolute XY motion; relative Z-only lifts are supported.')
            old=xy
            if 'X' in args or 'Y' in args:xy=(args.get('X',xy[0] if xy else 0.),args.get('Y',xy[1] if xy else 0.))
            de=args.get('E',0.) if relative else args.get('E',e)-e
            if 'E' in args:e=e+de if relative else args['E']
            if layer is not None and de>0 and old is not None and xy!=old and feature not in ('prime tower','wipe tower','custom','skirt'):
                if layer==next(iter(layers)):layers.first_layer_paths.append((old,xy))
                hull_points.extend((old,xy))
                extent=layers.extrusion_bounds.setdefault(layer,[old[0],old[1],old[0],old[1]])
                extent[:]=[min(extent[0],old[0],xy[0]),min(extent[1],old[1],xy[1]),max(extent[2],old[0],xy[0]),max(extent[3],old[1],xy[1])]
            if layer is None or de<=0 or old is None or xy==old or feature in skipped:continue
            if feature is None:raise TowerError(f'Reference extrusion at line {lineno} precedes any FEATURE/TYPE comment. Share the reference G-code so this extrusion can be identified.')
            if tool not in allowed:raise TowerError('Reference extrusion needs an explicit Tn matching the selected filaments.')
            if tool not in layers[layer]:layers[layer].append(tool)
            if 'support' in feature:layers.support_tools.add(tool)
            if last_print_tool is not None and tool!=last_print_tool:layers.pickup_layers.append(layer)
            last_print_tool=tool;pickup=False
    if layer is not None and hull_points:layers.layer_hulls[layer]=convex_outline(layers.layer_hulls.get(layer,[])+hull_points)
    if not layers or not any(layers.values()):raise TowerError('No reference layer/tool extrusion found.')
    return layers

def donor_schedule(layers,order,petg,height,step=None,first=None,materials=None):
    """Only identical material types may maintain each other's idle sections."""
    materials=materials or {s:('PETG' if s==petg else 'PLA') for s in order}
    groups={}
    for slot in order:groups.setdefault(materials[slot],[]).append(slot-1)
    last={key:tools[0] for key,tools in groups.items()};schedule=[];lo=0.
    for z in sorted(layers):
        if z>height+.00001:break
        if not math.isfinite(z) or z<=lo:raise TowerError('Invalid reference layer heights.')
        owners={}
        for key,tools in groups.items():
            active=[t for t in layers[z] if t in tools]
            donor=last[key] if last[key] in active or not active else active[0]
            for tool in tools:owners[tool]=tool if tool in active else donor
            last[key]=active[-1] if active else donor
        schedule.append({'z':z,'min_z':lo,'max_z':z,'tools':[owners[s-1] for s in order],
                         'reference_tools':layers[z]})
        lo=z
    return schedule

def align_support_layers(source,destination):
    """Prepare a working reference with the same support grid as a native tower."""
    with zipfile.ZipFile(source) as archive:
        files={name:archive.read(name) for name in archive.namelist()}
    settings=json.loads(files[SETTINGS])
    settings['enable_prime_tower']='0'
    settings['independent_support_layer_height']='0'
    differences=settings.get('different_settings_to_system')
    if differences is not None:
        if not differences:differences.append('')
        keys=set(filter(None,differences[0].split(';')))
        keys.update(('enable_prime_tower','independent_support_layer_height'))
        differences[0]=';'.join(sorted(keys))
    files[SETTINGS]=json.dumps(settings,indent=2).encode()
    with zipfile.ZipFile(destination,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,data in files.items():archive.writestr(name,data)
    return destination

def layer_profile(schedule):
    """Orca's piecewise constant height profile, indexed by build-object ordinal."""
    values=[]
    for row in schedule:
        lo,hi=row['min_z'],row['max_z'];h=hi-lo
        values.extend((lo,h,hi,h))
    if len(values)==4:values.extend(values[-2:])
    return 'object_id=1|'+ ';'.join(f'{v:.8f}' for v in values)+'\n'

def lane_dimensions(width,volume,min_height):
    # Rounded cells share 0.8 mm X-direction cross-ribs. Keep clear cell
    # depth between 3.2 and 6 mm and count ribs toward the volume budget.
    target=volume/(.84*min_height)
    corner_loss=(4-math.pi)*2.4**2
    for ribs in range(1,101):
        fixed=2*WALL*width-4*WALL**2+ribs*WALL*(width-2*WALL)-corner_loss+(ribs+1)*(4-math.pi)*1.6**2
        depth=max(2*WALL+(ribs+1)*3.2+ribs*WALL,(target-fixed)/(2*WALL))
        if depth<=2*WALL+(ribs+1)*6.+ribs*WALL:
            return depth,ribs
    raise TowerError('Requested purge volume needs an impractically deep tower. Increase tower width or reduce volume.')


def quad(a,b,c,d): return [(a,b,c),(a,c,d)]
def prism(p,z0,z1):
    ts=[]
    for i in range(1,len(p)-1):
        ts += [((*p[0],z0),(*p[i+1],z0),(*p[i],z0)),
               ((*p[0],z1),(*p[i],z1),(*p[i+1],z1))]
    for i,a in enumerate(p):
        b=p[(i+1)%len(p)]
        ts += quad((*a,z0),(*b,z0),(*b,z1),(*a,z1))
    return ts

def rect(w,h): return [(-w/2,-h/2),(w/2,-h/2),(w/2,h/2),(-w/2,h/2)]
def rounded(w,h,r):
    result=[]
    for cx,cy,start in [(w/2-r,h/2-r,0),(-w/2+r,h/2-r,90),
                        (-w/2+r,-h/2+r,180),(w/2-r,-h/2+r,270)]:
        for j in range(9):
            a=math.radians(start+j*90/8)
            result.append((cx+r*math.cos(a),cy+r*math.sin(a)))
    return result

def ring(outer,inner,height,transform):
    o=[transform(*p) for p in outer]; ii=[transform(*p) for p in inner]; ts=[]
    for i in range(len(o)):
        j=(i+1)%len(o)
        a,b,c,d=(*o[i],0),(*o[j],0),(*ii[j],0),(*ii[i],0)
        A,B,C,D=(*o[i],height),(*o[j],height),(*ii[j],height),(*ii[i],height)
        ts+=quad(a,b,B,A)+quad(d,D,C,c)+quad(a,d,c,b)+quad(A,B,C,D)
    return ts

def capsule(p,q,height,width=.8):
    angle=math.atan2(q[1]-p[1],q[0]-p[0]); r=width/2; poly=[]
    for center,start in [(q,angle-math.pi/2),(p,angle+math.pi/2)]:
        for j in range(17):
            a=start+j*math.pi/16
            poly.append((center[0]+r*math.cos(a),center[1]+r*math.sin(a)))
    return prism(poly,0,height)

def rib_outward_shift(count,lane=LANE,rib=25.):
    """Keep a 1 mm gap between opposing rounded, rotated ribs."""
    box_width=2*WALL+count*lane
    radius=min(3.,rib/2-.01)
    rib_span=2*((rib/2-radius)*math.sqrt(2)+radius)
    center_separation=box_width+2*(rib/2-.4)/math.sqrt(2)
    return max(0.,(rib_span+1.-center_separation)/2)

def geometry(count,height,width=LONG,rib=25.,lane=LANE,runs=1):
    """Fixed-width lanes; outer frame and rib positions adapt to filament count.

    Intersecting closed capsule solids are intentionally unioned by the slicer.
    Returns frame and one triangle list per filament lane, in local coordinates.
    """
    if not 1 <= count <= MAX_TOOLS: raise TowerError('Use one to twelve filament slots.')
    if height<=0 or not math.isfinite(height): raise TowerError('Invalid tower height.')
    bx=width+2*WALL; by=count*lane+2*WALL
    frame=ring(rect(bx,by),rect(width,count*lane),height,lambda x,y:(x+bx/2,y+by/2))
    corners=[(bx,by,45),(0,by,135),(0,0,225),(bx,0,315)]
    for x,y,angle in corners:
        a=math.radians(angle); co,si=math.cos(a),math.sin(a)
        radius=min(3.,rib/2-.01);inner=rib-1.6;inner_radius=min(2.2,inner/2-.01)
        shift_y=rib_outward_shift(count,lane,rib)*(1 if y>0 else -1)
        shift_x=rib_outward_shift(1,width,rib)*(1 if x>0 else -1)
        def transform(u,v):
            u+=rib/2-.4
            return x+u*co-v*si+shift_x,y+u*si+v*co+shift_y
        frame+=ring(rounded(rib,rib,radius),rounded(inner,inner,inner_radius),height,transform)
        c=rib/2-radius+(radius-.4)/math.sqrt(2)
        ends=[(x+(rib/2-.4-c)*co-v*si+shift_x,y+(rib/2-.4-c)*si+v*co+shift_y) for v in [-c,c]]
        targets=[(bx/2,y),(x,by/2)]
        if math.dist(ends[0],targets[0])>math.dist(ends[1],targets[0]): ends.reverse()
        # Adapt handle length when there are fewer than six filament lanes.
        handle=min(5.,by/4)
        for idx,(start,end) in enumerate(zip(ends,targets)):
            if idx==0:
                c1=(start[0],start[1]+(-1 if y>0 else 1)*handle)
                c2=(end[0]+(1 if x>0 else -1)*5,end[1])
            else:
                c1=(start[0]+(-1 if x>0 else 1)*5,start[1])
                c2=(end[0],end[1]+(1 if y>0 else -1)*handle)
            points=[]
            for j in range(65):
                t=j/64;s=1-t
                points.append(tuple(s**3*start[i]+3*s*s*t*c1[i]+3*s*t*t*c2[i]+t**3*end[i] for i in (0,1)))
            for p,q in zip(points,points[1:]): frame+=capsule(p,q,height)
    from brim_geometry import clear_frame_interior
    frame=clear_frame_interior(frame,height,width,count*lane,WALL)
    lanes=[]
    for k in range(count):
        y0=WALL+k*lane;y1=y0+lane
        ts=prism([(WALL,y0),(WALL+width,y0),(WALL+width,y1),(WALL,y1)],0,min(1.,height))
        from brim_geometry import braced_loop_mesh
        ts+=braced_loop_mesh(width,lane,height,WALL,runs,rounded,WALL,y0)
        lanes.append(ts)
    return frame,lanes

def lane_slab(triangles,height,lo,hi):
    """Rebuild a closed height span of geometry()'s base and loop walls.

    The first 12 triangles form the rectangular 0..1 mm base; all remaining
    triangles belong to loop walls with vertices only at 0 and height.
    """
    result=[]
    for source,top in ((triangles[:12],min(1.,height)),(triangles[12:],height)):
        upper=min(hi,top)
        if upper<=lo:continue
        result.extend(tuple((x,y,lo if z==0 else upper) for x,y,z in tri) for tri in source)
    return result

def bounds(triangles):
    pts=[v for t in triangles for v in t]
    return [min(v[i] for v in pts) for i in range(3)]+[max(v[i] for v in pts) for i in range(3)]

def mesh_xml(parent,triangles):
    mesh=ET.SubElement(parent,Q('mesh'));vs=ET.SubElement(mesh,Q('vertices'));fs=ET.SubElement(mesh,Q('triangles'))
    table={};faces=[]
    for tri in triangles:
        face=[]
        for v in tri:
            v=tuple(round(x,6) for x in v)
            if v not in table:table[v]=len(table)
            face.append(table[v])
        if len(set(face))!=3: raise TowerError('Degenerate triangle in generated mesh.')
        faces.append(face)
    for v in table:ET.SubElement(vs,Q('vertex'),dict(zip(('x','y','z'),map(str,v))))
    for face in faces:ET.SubElement(fs,Q('triangle'),dict(zip(('v1','v2','v3'),map(str,face))))

def metadata(el):return {x.get('key'):x.get('value') for x in el.findall('metadata') if x.get('key')}
def set_meta(el,key,value):
    found=next((x for x in el.findall('metadata') if x.get('key')==key),None)
    if found is None:found=ET.SubElement(el,'metadata')
    found.set('key',key);found.set('value',str(value))
def xml_bytes(root):return ET.tostring(root,encoding='utf-8',xml_declaration=True)
def truth(v):return str(v).lower() in ('1','true')
def affine(s=None):
    v=list(map(float,s.split())) if s else [1,0,0,0,1,0,0,0,1,0,0,0]
    if len(v)!=12:raise TowerError('Invalid 3MF transformation.')
    return [[v[c*3+r] for c in range(4)] for r in range(3)]+[[0,0,0,1]]
def multiply(a,b):return [[sum(a[i][k]*b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]
def point(a,p):return tuple(sum(a[i][j]*p[j] for j in range(3))+a[i][3] for i in range(3))

def plate_inventory(config,root):
    """Detect existing tower geometry by actual plate membership, even after Orca saves."""
    objects={o.get('id'):o for o in config.findall('object')}
    names={o.get('id'):o.get('name','') for o in root.findall('./'+Q('resources')+'/'+Q('object'))}
    tower_ids={oid for oid in set(objects)|set(names)
               if oid in objects and metadata(objects[oid]).get('name','').startswith(PREFIX)}
    tower_ids.update(oid for oid,name in names.items() if name.startswith(PREFIX))
    tower_ids.update(oid for oid,obj in objects.items() if any(metadata(part).get('name','').startswith(PREFIX) for part in obj.findall('part')))
    plates=config.findall('plate');result=[]
    for i,plate in enumerate(plates or [ET.Element('plate')]):
        members={metadata(x).get('object_id') for x in plate.findall('model_instance')}
        if len(plates)<=1:members.update(x.get('objectid') for x in root.findall('./'+Q('build')+'/'+Q('item')))
        occupied=bool(members & tower_ids)
        result.append({'number':i+1,'name':metadata(plate).get('plater_name','') or f'Plate {i+1}',
                       'has_tower':occupied})
    return result

def manifest_entries(value):
    return value.get('towers',[]) if 'towers' in value else [value]

def pack_manifests(entries):
    return entries[0] if len(entries)==1 else {'format_version':4,'towers':entries}

def without_tower(source,number,target):
    """Remove only the selected plate's wizard assembly in a working copy."""
    with zipfile.ZipFile(source) as z:files={n:z.read(n) for n in z.namelist()}
    root=ET.fromstring(files[MODEL]);cfg=ET.fromstring(files[MODEL_SETTINGS])
    resources=root.find(Q('resources'));build=root.find(Q('build'))
    plates=cfg.findall('plate');plate=plates[number-1] if plates else None
    objects={o.get('id'):o for o in resources.findall(Q('object'))}
    members={metadata(i).get('object_id') for i in plate.findall('model_instance')} if len(plates)>1 else {i.get('objectid') for i in build.findall(Q('item'))}
    ids=set()
    for o in cfg.findall('object'):
        oid=o.get('id')
        if oid not in members or oid not in objects:continue
        names=[metadata(o).get('name',''),objects[oid].get('name','')]
        parts=[metadata(part).get('name','') for part in o.findall('part')]
        if any(re.fullmatch(r'IPT_ASSEMBLY(?:_PLATE_\d+)?',n) for n in names) or any(n.startswith('IPT_') and n.endswith('_frame') for n in parts):
            ids.add(oid)
    if not ids:raise TowerError('Could not identify the existing wizard assembly safely.')
    if any(metadata(i).get('object_id') in ids for p in plates if p is not plate for i in p.findall('model_instance')):
        raise TowerError('The same tower object is shared across plates. Make its instances independent first.')
    removed=[]
    for index,item in enumerate(build.findall(Q('item')),1):
        if item.get('objectid') in ids:removed.append(index);build.remove(item)
    if not removed:raise TowerError('Existing tower has no matching build item.')
    children=set()
    for oid in ids:
        obj=objects[oid]
        children.update(c.get('objectid') for c in obj.iter(Q('component')) if not c.get('{'+PROD+'}path'))
        resources.remove(obj)
    kept={n.get('objectid') for n in root.iter() if n.get('objectid')}
    for oid in children-kept:
        if oid in objects and oid not in ids:resources.remove(objects[oid])
    for o in cfg.findall('object'):
        if o.get('id') in ids:cfg.remove(o)
    if plate is not None:
        for i in plate.findall('model_instance'):
            if metadata(i).get('object_id') in ids:plate.remove(i)
    for group in cfg.findall('assemble'):
        for i in group.findall('assemble_item'):
            if i.get('object_id') in ids:group.remove(i)
    def renumber(i):return str(i-sum(j<i for j in removed))
    for path in ('Metadata/layer_config_ranges.xml','Metadata/cut_information.xml'):
        if path not in files:continue
        doc=ET.fromstring(files[path])
        for obj in doc.findall('object'):
            i=int(obj.get('id'))
            if i in removed:doc.remove(obj)
            else:obj.set('id',renumber(i))
        files[path]=xml_bytes(doc)
    for path in ('Metadata/layer_heights_profile.txt','Metadata/brim_ear_points.txt'):
        if path not in files:continue
        lines=[]
        for line in files[path].decode().splitlines(keepends=True):
            match=re.search(r'object_id=(\d+)',line)
            if match:
                i=int(match[1])
                if i in removed:continue
                line=line[:match.start(1)]+renumber(i)+line[match.end(1):]
            lines.append(line)
        files[path]=''.join(lines).encode()
    sidecar=Path(str(source)+'.ipt.json')
    data=files.pop(MANIFEST,None)
    if data is None and sidecar.exists():data=sidecar.read_bytes()
    if data:
        entries=[m for m in manifest_entries(json.loads(data)) if m.get('plate_number',1)!=number]
        if entries:files[MANIFEST]=json.dumps(pack_manifests(entries)).encode()
    files[MODEL]=xml_bytes(root);files[MODEL_SETTINGS]=xml_bytes(cfg)
    with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED) as z:
        for name,data in files.items():z.writestr(name,data)
    return target

class Project:
    def __init__(self,path,plate_number=None,slicer_branch="mainline"):
        self.feature_keys=("wall_filament","sparse_infill_filament","solid_infill_filament") if slicer_branch=="snapmaker" else FEATURE_KEYS
        self.slicer_branch=slicer_branch
        with zipfile.ZipFile(path) as z:
            if len(z.namelist())!=len(set(z.namelist())):raise TowerError('Duplicate ZIP entries.')
            self.files={n:z.read(n) for n in z.namelist()}
        for n in (MODEL,SETTINGS,MODEL_SETTINGS):
            if n not in self.files:raise TowerError('Save a full Orca project (.3mf), not just geometry or sliced G-code.')
        self.root=ET.fromstring(self.files[MODEL]);self.settings=json.loads(self.files[SETTINGS]);self.config=ET.fromstring(self.files[MODEL_SETTINGS])
        self.resources=self.root.find(Q('resources'));self.build=self.root.find(Q('build'))
        if self.resources is None or self.build is None:raise TowerError('Missing 3MF resources/build.')
        if self.root.get('unit','millimeter')!='millimeter':raise TowerError('Only millimeter projects are supported.')
        plates=self.config.findall('plate')
        if len(plates)>1 and plate_number is None:raise TowerError('Select a plate number with --plate for a multi-plate project.')
        self.plate_number=plate_number or 1
        if not 1<=self.plate_number<=max(1,len(plates)):raise TowerError('Plate number is outside this project.')
        self.plate=plates[self.plate_number-1] if plates else ET.SubElement(self.config,'plate')
        self.plate_inventory=plate_inventory(self.config,self.root)
        if self.plate_inventory[self.plate_number-1]['has_tower']:
            raise TowerError(f'Plate {self.plate_number} already contains a generated prime tower. Remove it before regenerating.')
        self.previous_manifests=[]
        manifest_data=self.files.get(MANIFEST)
        sidecar=Path(str(path)+'.ipt.json')
        if manifest_data is None and sidecar.exists():manifest_data=sidecar.read_bytes()
        if manifest_data:
            occupied={p['number'] for p in self.plate_inventory if p['has_tower']}
            self.previous_manifests=[m for m in manifest_entries(json.loads(manifest_data)) if m.get('plate_number',1) in occupied]
        self.plate_offset=[0.,0.]
        if len(plates)>1:
            bed=[tuple(map(float,str(v).split('x'))) for v in self.settings['printable_area']]
            width=max(p[0] for p in bed)-min(p[0] for p in bed);depth=max(p[1] for p in bed)-min(p[1] for p in bed)
            cols=math.ceil(math.sqrt(len(plates)));index=self.plate_number-1
            self.plate_offset=[(index%cols)*width*1.2,-(index//cols)*depth*1.2]
        self.models={}
        for name,data in self.files.items():
            if name.endswith('.model'):
                r=ET.fromstring(data)
                if r.get('unit','millimeter')!='millimeter':raise TowerError('Only millimeter model parts are supported.')
                self.models[name]={o.get('id'):o for o in r.findall('./'+Q('resources')+'/'+Q('object'))}
        self.objects={o.get('id'):o for o in self.config.findall('object')}
        self.items=[x for x in self.build.findall(Q('item')) if x.get('printable','1')!='0']
        if len(plates)>1:
            members={(metadata(x).get('object_id'),int(metadata(x).get('instance_id','0'))) for x in self.plate.findall('model_instance')}
            counts={};selected=[]
            for item in self.build.findall(Q('item')):
                oid=item.get('objectid');idx=counts.get(oid,0);counts[oid]=idx+1
                if (oid,idx) in members and item.get('printable','1')!='0':selected.append(item)
            self.items=selected
        if not self.items:raise TowerError('No printable reference objects.')
        if truth(self.settings.get('single_extruder_multi_material','1')):raise TowerError('Select a multi-toolhead profile; Single Extruder Multi Material must be off.')
        if truth(self.settings.get('spiral_mode','0')):raise TowerError('Spiral vase mode is incompatible.')
        self.world_points=[]
        for item in self.items:self.world_points+=self.vertices(MODEL,item.get('objectid'),affine(item.get('transform')),set())
        self.world_points=[(x-self.plate_offset[0],y-self.plate_offset[1],z) for x,y,z in self.world_points]
        if not self.world_points:raise TowerError('Reference has no printable mesh.')
        self.reference_bounds=[min(p[i] for p in self.world_points) for i in range(3)]+[max(p[i] for p in self.world_points) for i in range(3)]
        if self.reference_bounds[5]<=0:raise TowerError('Reference objects have no printable geometry above the build plate.')

    def vertices(self,path,oid,matrix,seen):
        key=(path,oid)
        if key in seen:raise TowerError('Cyclic 3MF components.')
        obj=self.models.get(path,{}).get(oid)
        if obj is None:raise TowerError('Unresolved 3MF component: '+str(key))
        result=[]
        mesh=obj.find(Q('mesh'))
        if mesh is not None:
            for v in mesh.findall('./'+Q('vertices')+'/'+Q('vertex')):
                result.append(point(matrix,tuple(float(v.get(k,'0')) for k in ('x','y','z'))))
        for c in obj.findall('./'+Q('components')+'/'+Q('component')):
            cfg=self.objects.get(oid) if path==MODEL else None
            part=next((p for p in cfg.findall('part') if p.get('id')==c.get('objectid')),None) if cfg is not None else None
            if part is not None and part.get('subtype','normal_part')!='normal_part':continue
            target=c.get('{'+PROD+'}path')
            child=posixpath.normpath(target.lstrip('/') if target and target.startswith('/') else posixpath.join(posixpath.dirname(path),target)) if target else path
            result+=self.vertices(child,c.get('objectid'),multiply(matrix,affine(c.get('transform'))),seen|{key})
        return result

    def used_filaments(self,explicit=None):
        settings=self.settings;types=settings.get('filament_type',[])
        if not isinstance(types,list):raise TowerError('Missing filament_type list.')
        used=set(explicit or [])
        if not explicit:
            for path,objects in self.models.items():
                if any('paint_color' in t.attrib for o in objects.values() for t in o.iter(Q('triangle'))):
                    raise TowerError('Painted materials need an explicit --filaments list of used Orca slot numbers.')
            for item in self.items:
                obj=self.objects.get(item.get('objectid'))
                if obj is None:used.add(1);continue
                om=metadata(obj);default=int(om.get('extruder','1')) or 1
                parts=obj.findall('part') or obj.findall('volume')
                normal=[x for x in parts if x.get('subtype','normal_part')=='normal_part']
                if not normal:used.add(default)
                for part in normal:used.add(int(metadata(part).get('extruder',str(default))) or default)
                sources=[settings,om]+[metadata(x) for x in parts]
                for source in sources:
                    for key in self.feature_keys:
                        value=int(source.get(key,'0') or 0)
                        if value:used.add(value)
                    if truth(source.get('enable_support',settings.get('enable_support','0'))):
                        for key in ('support_filament','support_interface_filament'):
                            value=int(source.get(key,settings.get(key,'0')) or 0)
                            if value:used.add(value)
        if not used or any(i<1 or i>min(MAX_TOOLS,len(types)) for i in used):raise TowerError('Used filament slot is outside the project filament list.')
        materials={i:material_key(types[i-1]) for i in used}
        if any(not m or m in ('UNKNOWN','OTHER') for m in materials.values()):
            raise TowerError('Assign explicit filament material types in the original 3MF.')
        frame=choose_frame(sorted(used),materials)
        # Group identical types, keeping frame material last for legacy layouts.
        order=sorted(used,key=lambda i:(materials[i]==materials[frame],materials[i],i))
        return order,frame

    def place(self,b,origin=None,clearance=8.,frame_bounds=None,layer_bounds=None,first_layer=None,tower_height=None,footprints=None,first_paths=None,layer_hulls=None):
        bed=self.settings.get('printable_area',[])
        try:poly=[tuple(map(float,str(x).split('x'))) for x in bed]
        except ValueError:raise TowerError('Invalid printable area.')
        if len(poly)<4:raise TowerError('A rectangular printable_area is required.')
        minx,maxx=min(x for x,y in poly),max(x for x,y in poly);miny,maxy=min(y for x,y in poly),max(y for x,y in poly)
        if any(abs(x-minx)>.001 and abs(x-maxx)>.001 or abs(y-miny)>.001 and abs(y-maxy)>.001 for x,y in poly):
            raise TowerError('Only rectangular beds are supported in this version.')
        rb=self.reference_bounds; margin=3.
        def separated(a,r,gap):
            return a[2]+gap<=r[0] or a[0]-gap>=r[2] or a[3]+gap<=r[1] or a[1]-gap>=r[3]
        obstacles=[]
        if layer_bounds and frame_bounds is not None:
            # Use deposited model/support/brim paths; the generated brim exists
            # only on the first layer, not alongside upper model overhangs.
            for z,extent in layer_bounds.items():
                if z<=tower_height+.001:
                    obstacles.append((b if z<=first_layer+.001 else frame_bounds,extent,clearance+.5))
        else:
            # Without a reference slice, conservatively include original brims.
            extra=0.
            for item in self.items:
                options=dict(self.settings);obj=self.objects.get(item.get('objectid'))
                if obj is not None:options.update(metadata(obj))
                if options.get('brim_type','no_brim') not in ('no_brim','inner_only'):
                    extra=max(extra,float(options.get('brim_width',0) or 0)+float(options.get('brim_object_gap',0) or 0))
            obstacles=[(b,[rb[0],rb[1],rb[3],rb[4]],clearance+extra)]
        shape_obstacles=None
        if footprints is not None and layer_bounds and first_paths:
            from shapely.geometry import MultiLineString,box,MultiPoint
            from shapely.ops import unary_union
            from shapely.affinity import translate
            first_obstacle=MultiLineString(first_paths).buffer(clearance+.5)
            upper=[MultiPoint(layer_hulls[z]).convex_hull if layer_hulls and z in layer_hulls else box(*extent) for z,extent in layer_bounds.items() if first_layer+.001<z<=tower_height+.001]
            shape_obstacles=[(footprints[1],first_obstacle)]
            if upper:shape_obstacles.append((footprints[0],unary_union(upper).buffer(clearance+.5)))
        def okay(x,y):
            tb=[x+b[0],y+b[1],x+b[3],y+b[4]]
            if not (minx+margin<=tb[0] and tb[2]<=maxx-margin and miny+margin<=tb[1] and tb[3]<=maxy-margin):return False
            if shape_obstacles is not None:
                if any(translate(shape,x,y).intersects(obstacle) for shape,obstacle in shape_obstacles):return False
            else:
                for shape,extent,gap in obstacles:
                    if not separated([x+shape[0],y+shape[1],x+shape[3],y+shape[4]],extent,gap):return False
            ex=self.settings.get('bed_exclude_area',[])
            if ex:
                try:ep=[tuple(map(float,str(v).split('x'))) for v in ex]
                except ValueError:raise TowerError('Invalid bed exclusion area.')
                eb=[min(v[0] for v in ep),min(v[1] for v in ep),max(v[0] for v in ep),max(v[1] for v in ep)]
                if not (tb[2]<eb[0] or tb[0]>eb[2] or tb[3]<eb[1] or tb[1]>eb[3]):return False
            return True
        if origin:
            if not okay(*origin):raise TowerError('Requested tower position is outside the bed or too close to reference/excluded area.')
            return origin
        for y in range(math.ceil(miny+margin-b[1]),math.floor(maxy-margin-b[4])+1,5):
            for x in range(math.ceil(minx+margin-b[0]),math.floor(maxx-margin-b[3])+1,5):
                if okay(x,y):return (float(x),float(y))
        raise TowerError('No clear tower position found. Move the reference or supply --origin X Y.')

    def generate(self,output,filaments=None,origin=None,clearance=2.,reference_gcode=None,width=30.,rib_size=5.,purge_volume=5.,support_slot=None,frame_slot=None,brim_width=5.,brim_thickness=.6):
        preserved_positions=[(node,'transform',node.get('transform')) for node in self.root.iter() if node.get('transform') is not None]
        preserved_positions += [(node,'value',node.get('value')) for node in self.config.iter('metadata') if node.get('key') in ('matrix','source_offset_z')]
        width=float(width);rib_size=float(rib_size);purge_volume=float(purge_volume);brim_width=float(brim_width)
        if not all(map(math.isfinite,(width,rib_size,purge_volume,brim_width))) or not 10<=width<=200 or not 5<=rib_size<=100 or not 0<purge_volume<=1000 or not 0<=brim_width<=100:
            raise TowerError('Tower width must be 10–200 mm, ribs 5–100 mm, purge volume greater than 0 and at most 1000 mm³, and brim width 0–100 mm.')
        brim_thickness=float(brim_thickness)
        if not math.isfinite(brim_thickness) or not .5<=brim_thickness<=1.5:
            raise TowerError('Brim thickness must be 0.5–1.5 mm.')
        layers=None
        if reference_gcode:
            types=self.settings.get('filament_type',[])
            if not isinstance(types,list):raise TowerError('Missing filament_type list.')
            layers=reference_layers(reference_gcode,set(range(min(MAX_TOOLS,len(types)))))
            detected={tool+1 for tools in layers.values() for tool in tools}
            if filaments is not None and set(filaments)!=detected:
                raise TowerError('--filaments must match the slots actually extruding in the reference G-code: '+','.join(map(str,sorted(detected))))
            filaments=sorted(detected)
        if layers is not None and len(filaments)==1:
            return {'skipped':True,'plate_number':self.plate_number,'reason':'No prime tower needed—only one filament is used.'}
        if not frame_slot:raise TowerError('Select the prime tower outer wall and ribs filament for this plate.')
        order,petg=self.used_filaments(filaments)
        if not math.isfinite(clearance) or clearance<0:raise TowerError('Clearance must be nonnegative.')
        materials={s:material_key(self.settings['filament_type'][s-1]) for s in order}
        petg=choose_frame(order,materials,int(frame_slot) if frame_slot else None)
        support_slots=sorted(t+1 for t in layers.support_tools) if layers is not None else []
        if support_slot:
            support_slot=int(support_slot)
            if support_slot not in order:raise TowerError('Selected support slot is not used in the reference slice.')
            if support_slots and support_slot not in support_slots:raise TowerError('Selected support slot does not print supports in the reference. Change the original support assignment and reslice.')
        height=self.reference_bounds[5]
        schedule=None;areas=None
        step=float(self.settings.get('layer_height',.2));first=float(self.settings.get('initial_layer_print_height',step))
        if layers is not None:
            if abs(max(layers)-self.reference_bounds[5])>max(step,first)+.001:
                raise TowerError('Reference G-code height does not match this project.')
            height=max(layers.pickup_layers) if layers.pickup_layers else min(layers)
            from material_schedule import plan_areas
            areas,schedule=plan_areas(layers,materials,petg,height)
            first=schedule[0]['z']
            if abs(first-float(self.settings.get('initial_layer_print_height',step)))>.001:
                raise TowerError('Reference first layer differs from project settings. Save matching settings and regenerate.')
        maximum=float(self.settings.get('printable_height','100000'))
        if height>maximum:raise TowerError('Required priming height exceeds printable height.')
        min_height=min(r['max_z']-r['min_z'] for r in schedule) if schedule else min(step,first)
        if min_height<=0:raise TowerError('Invalid layer height.')
        if schedule:
            for slot in order:
                def setting_value(key,default):
                    value=self.settings.get(key,default)
                    if isinstance(value,list):value=value[min(slot-1,len(value)-1)] if value else default
                    return float(value)
                nozzle=setting_value('nozzle_diameter',.4)
                minimum=setting_value('min_layer_height',.07) or .07
                maximum_layer=setting_value('max_layer_height',nozzle*.75) or nozzle*.75
                for row in schedule[1:]:
                    if slot-1!=row['frame_tool'] and slot-1 not in row['tools']:continue
                    delta=round(row['max_z']-row['min_z'],5)
                    if delta<minimum-.00001 or delta>maximum_layer+.00001:
                        raise TowerError(f'Reference layer at Z={row["z"]:g} is {delta:g} mm; slot {slot} permits {minimum:g}–{maximum_layer:g} mm. Disable Independent support layer height, reslice the reference, and regenerate. If already disabled, align the objects’ layer grids.')
        if areas is None:
            raise TowerError('Reference G-code is required to count peak filament usage and the final filament change.')
        lane_width,runs=lane_dimensions(width,purge_volume,min_height)
        frame,lanes=geometry(len(areas),height,width,rib_size,lane_width,runs)
        # Shell-only priming must still meet the requested volume. Increase
        # depth only when necessary, allowing margin for rounded bead cross sections.
        for attempt in range(8):
            shell_area=sum(abs((b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0]))/2
                           for a,b,c in frame if a[2]==b[2]==c[2]==0)
            if shell_area*min_height>=purge_volume*1.25:break
            lane_width*=max(1.1,purge_volume*1.25/(shell_area*min_height))
            frame,lanes=geometry(len(areas),height,width,rib_size,lane_width,runs)
        else:raise TowerError('Requested shell priming volume cannot fit this tower geometry.')
        # Frame and its material lane remain distinct volumes.
        b=bounds(frame)
        if schedule:
            brim_layers=next((i+1 for i,row in enumerate(schedule) if row['z']>=brim_thickness-1e-8),len(schedule))
        else:
            brim_layers=min(1+max(0,math.ceil((brim_thickness-first-1e-8)/step)),1+max(0,math.ceil((height-first)/step)))
        brim_height=min(height,schedule[brim_layers-1]['z'] if schedule else first+(brim_layers-1)*step)
        shell=frame;brim_mesh=[];fins=[];gussets=[]
        if brim_width>0:
            from brim_geometry import make_brim,make_gussets
            fins,gussets=make_gussets(frame,brim_width,brim_height,height,width+2*WALL,len(areas)*lane_width+2*WALL)
            brim_mesh=make_brim(frame,brim_width,brim_height)
            frame=frame+brim_mesh+fins
        placement=bounds(frame)
        rotation=0
        # Start at the front corner with the whole brim inside the bed,
        # then move 5 mm inward on both axes. The user adjusts placement in Orca.
        bed=[tuple(map(float,str(v).split('x'))) for v in self.settings['printable_area']]
        xy=(min(x for x,y in bed)+3.-placement[0]+5.,
            min(y for x,y in bed)+3.-placement[1]+5.)
        if origin is not None:xy=(origin[0]+5.,origin[1]+5.)
        objid=max([int(x.get('id','0')) for x in self.resources]+[0])+1
        manifest_lanes=[]
        overrides={'seam_slope_type':'none','seam_slope_inner_walls':'0','seam_slope_min_length':'0',
          'seam_position':'back','seam_gap':'10%','wall_generator':'classic','wall_loops':'2','sparse_infill_density':'100%',
          'top_shell_layers':'0','bottom_shell_layers':'0',
          'top_shell_thickness':'0','bottom_shell_thickness':'0',
          'enable_support':'0','brim_type':'no_brim','brim_width':'0','brim_object_gap':'0','ironing_type':'no ironing',
          'flush_into_infill':'0','flush_into_objects':'0','flush_into_support':'0'}
        name='IPT_ASSEMBLY' if len(self.plate_inventory)==1 else f'IPT_ASSEMBLY_PLATE_{self.plate_number}'
        topid=objid;objid+=1
        top=ET.Element(Q('object'),{'id':str(topid),'type':'model','name':name})
        components=ET.SubElement(top,Q('components'))
        cfg=ET.Element('object',{'id':str(topid)})
        for key,value in {'name':name,'extruder':str(petg),**overrides,**({key:'0' for key in self.feature_keys} if self.slicer_branch=='mainline' else {key:str(petg) for key in self.feature_keys})}.items():set_meta(cfg,key,value)
        # Each material part contains all the vertical spans assigned to that
        # tool. This preserves donor assignments inside one movable object.
        material_meshes={slot:[] for slot in order}
        for k,area in enumerate(areas):
            slot=area['tool']+1
            lane_name=f'IPT_F{slot:02d}_'+materials[slot]
            if schedule:
                spans=[]
                for row in schedule:
                    if row['tools'][k] is None:continue
                    owner=row['tools'][k]+1;lo=row['min_z'];hi=min(area['height'],row['max_z'])
                    if hi<=lo:continue
                    if spans and spans[-1][0]==owner:spans[-1][2]=hi
                    else:spans.append([owner,lo,hi])
                for owner,lo,hi in spans:material_meshes[owner]+=lane_slab(lanes[k],height,lo,hi)
            else:material_meshes[slot]+=lanes[k]
            lane_bounds=[WALL,WALL+k*lane_width,WALL+width,WALL+(k+1)*lane_width]
            if rotation:lane_bounds=[-lane_bounds[3],lane_bounds[0],-lane_bounds[1],lane_bounds[2]]
            manifest_lanes.append({'filament_slot':slot,'tool':slot-1,'material':materials[slot],
                'name':lane_name,'height':area['height'],'tools':area['tools'],'bounds':[v+xy[i%2] for i,v in enumerate(lane_bounds)]})
        meshes=[(f'IPT_F{slot:02d}_material',slot,material_meshes[slot]) for slot in order]
        from frame_schedule import split_frame
        frame_rows=schedule
        # Snapmaker may ignore the last-layer sequence. Avoid introducing an
        # idle shell pickup when only the continuing lane tool prints this layer.
        last=schedule[-1]
        if (self.slicer_branch=='snapmaker' and len(schedule)>1 and max(layers)>height
                and len(last['reference_tools'])==1 and last['frame_tool'] not in last['reference_tools']
                and set(last['tools'])-{None}==set(last['reference_tools'])):
            frame_rows=schedule[:-1]
            last['frame_omitted']=True
        for slot,triangles in split_frame(shell,brim_mesh,fins,height,brim_height,frame_rows).items():
            meshes.append((f'IPT_F{slot:02d}_'+materials[petg]+'_frame',slot,triangles))
        for part_name,slot,triangles in meshes:
            if not triangles:continue
            if rotation:triangles=[tuple((-y,x,z) for x,y,z in tri) for tri in triangles]
            meshid=objid;objid+=1
            meshobj=ET.SubElement(self.resources,Q('object'),{'id':str(meshid),'type':'model'})
            mesh_xml(meshobj,triangles)
            ET.SubElement(components,Q('component'),{'objectid':str(meshid)})
            part=ET.SubElement(cfg,'part',{'id':str(meshid),'subtype':'normal_part'})
            for key,value in {'name':part_name,'extruder':str(slot),**{key:str(slot) for key in self.feature_keys}}.items():set_meta(part,key,value)
            if part_name.endswith('_material'):
                # Follow rounded cell boundaries without creating tiny inner-wall
                # triangles or infill reversals at the cross-rib junctions.
                for key,value in {'wall_loops':'1','sparse_infill_density':'0%',
                                  'bottom_shell_layers':'1','bottom_shell_thickness':'1',
                                  'filter_out_gap_fill':'999999'}.items():set_meta(part,key,value)
            if part_name.endswith('_frame'):
                # Keep the built-in brim solid; avoid extra shell and rib infill.
                for key,value in {'wall_loops':'1','sparse_infill_density':'0%',
                                  'bottom_shell_layers':'1','bottom_shell_thickness':str(brim_height),
                                  'filter_out_gap_fill':'999999'}.items():set_meta(part,key,value)
            ET.SubElement(part,'mesh_stat',{'face_count':str(len(triangles))})
        self.resources.append(top)
        item=ET.Element(Q('item'),{'objectid':str(topid),'transform':f'1 0 0 0 1 0 0 0 1 {xy[0]+self.plate_offset[0]} {xy[1]+self.plate_offset[1]} 0','printable':'1'})
        self.build.insert(0,item);self.config.insert(0,cfg)
        instance=ET.Element('model_instance')
        first_instance=self.plate.find('model_instance')
        self.plate.insert(list(self.plate).index(first_instance) if first_instance is not None else len(self.plate),instance)
        for key,value in [('object_id',topid),('instance_id',0),('identify_id',topid+100000)]:set_meta(instance,key,value)
        # Orca indexes these files by build-object order, not 3MF resource ID.
        range_path='Metadata/layer_config_ranges.xml'
        ranges=ET.fromstring(self.files[range_path]) if range_path in self.files else ET.Element('objects')
        for obj in ranges.findall('object'):obj.set('id',str(int(obj.get('id'))+1))
        for path in ('Metadata/layer_heights_profile.txt','Metadata/brim_ear_points.txt'):
            if path in self.files:
                self.files[path]=re.sub(r'object_id=(\d+)',lambda m:'object_id='+str(int(m[1])+1),self.files[path].decode()).encode()
        if schedule:
            profile_path='Metadata/layer_heights_profile.txt'
            self.files[profile_path]=(layer_profile(schedule)+self.files.get(profile_path,b'').decode()).encode()
        cut_path='Metadata/cut_information.xml'
        if cut_path in self.files:
            cut=ET.fromstring(self.files[cut_path])
            for obj in cut.findall('object'):obj.set('id',str(int(obj.get('id'))+1))
            self.files[cut_path]=xml_bytes(cut)
        if len(ranges):self.files[range_path]=xml_bytes(ranges)
        for key,value in [('print_sequence','by layer'),('print_order','as_obj_list'),
                          ('flush_into_objects','0'),('flush_into_infill','0'),('flush_into_support','0'),('exclude_object','1')]:
            self.settings[key]=value
        for key in ('print_sequence','print_order'):
            set_meta(self.plate,key,self.settings[key])
        # Orca's 3MF importer ignores this key in plate metadata.
        # The supported project setting must be disabled as well.
        self.settings['enable_prime_tower']='0'
        self.settings['independent_support_layer_height']='0'
        # GUI preset loading applies only settings marked as project overrides.
        differences=self.settings.get('different_settings_to_system')
        if differences is not None:
            if not differences:differences.append('')
            keys=set(filter(None,differences[0].split(';')))
            keys.update(('enable_prime_tower','independent_support_layer_height','print_order','print_sequence','flush_into_objects','flush_into_infill','flush_into_support'))
            differences[0]=';'.join(sorted(keys))
        set_meta(self.plate,'enable_prime_tower','0')
        # Discard stale preview/toolpath references; do not retain old sliced output.
        for child in list(self.plate):
            if child.tag=='metadata' and child.get('key') in ('gcode_file','thumbnail_file','thumbnail_no_light_file','top_file','pick_file','first_layer_print_sequence','other_layers_print_sequence','other_layers_print_sequence_nums'):
                self.plate.remove(child)
        if any(node.get(attribute)!=value for node,attribute,value in preserved_positions):
            raise TowerError('Internal error: an original object position changed while adding the tower.')
        # End the last tower layer on the tool that continues above it.
        continuing=next((used[0] for z,used in sorted(layers.items()) if z>height+1e-5 and used),None)
        if continuing is not None:
            slots=[i+1 for i in range(len(types)) if i!=continuing]+[continuing+1]
            if len(schedule)==1:
                set_meta(self.plate,'first_layer_print_sequence',' '.join(map(str,slots)))
            else:
                set_meta(self.plate,'other_layers_print_sequence_nums','1')
                set_meta(self.plate,'other_layers_print_sequence',' '.join(map(str,[len(schedule),len(schedule)]+slots)))
        self.files[MODEL]=xml_bytes(self.root);self.files[SETTINGS]=json.dumps(self.settings,indent=2).encode();self.files[MODEL_SETTINGS]=xml_bytes(self.config)
        manifest={'format_version':4,'assembly_name':name,'status':'requires_exported_gcode_audit','geometry':'v15_full_flow_braced_loops','priming_path_checks':True,
            'filament_flow_ratios':self.settings.get('filament_flow_ratio',['1']*MAX_TOOLS),'reference_height':self.reference_bounds[5],
            'outer_box_dimensions':[width+2*WALL,len(areas)*lane_width+2*WALL],
            'width':width,'rib_size':rib_size,'purge_volume':purge_volume,'serpentine_runs':0,'priming_path':'cross_braced_rounded_rectangle','cross_ribs':runs,
            'frame_slot':petg,'frame_tool':petg-1,'frame_material':materials[petg],
            'frame_primes_on_shell':True,'single_gusset_below_mm':30.,
            'support_slot':support_slot,'detected_support_slots':support_slots,
            'brim_width':brim_width,'brim_thickness':brim_thickness,'brim_gap':0.,'brim_geometry':True,'first_layer_height':first,
            'brim_layers':brim_layers if brim_width else 0,'brim_height':brim_height if brim_width else 0.,'gussets':gussets,
            'plate_number':self.plate_number,'plate_offset':self.plate_offset,
            'placement_rotation':rotation,'placement_clearance':clearance,'tower_height':height,'origin':list(xy),'petg_slot':petg,'petg_tool':petg-1,
            'lane_width':lane_width,'lanes':manifest_lanes,'tower_bounds':[xy[0]+b[0],xy[1]+b[1],xy[0]+b[3],xy[1]+b[4]],
            'every_filament_every_layer':False,'every_section_every_layer':False,
            'used_filament_slots':sorted(order),'used_materials':{str(slot):kind for slot,kind in materials.items()},
            'reference_layer_tools':{str(z):tools for z,tools in layers.items()} if layers is not None else None,
            'filament_diameters':self.settings.get('filament_diameter',['1.75']*MAX_TOOLS),
            'layer_schedule':schedule,'tool_mapping':'Orca slot n -> T(n-1); verify against printer profile',
            'limitations':['No native plugin API in Orca 2.4.2.','Requires G-code audit before use as prime tower replacement.',
              'A later pickup on the same layer may lack another section pass; audit rejects it.',
              'Tower is ordinary geometry; no automatic adaptive per-pickup volume or scheduling.']}
        assembly=bounds(frame)
        manifest['assembly_bounds']=[xy[0]+assembly[0],xy[1]+assembly[1],xy[0]+assembly[3],xy[1]+assembly[4]]
        registry=pack_manifests(self.previous_manifests+[manifest])
        self.files[MANIFEST]=json.dumps(registry,indent=2).encode()
        output=Path(output)
        if output.exists():raise TowerError('Output already exists; choose a new filename.')
        sidecar=Path(str(output)+'.ipt.json')
        if sidecar.exists():raise TowerError('Audit metadata file already exists; choose a new output filename.')
        output.parent.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(output,'x',zipfile.ZIP_DEFLATED) as z:
            for name,data in self.files.items():
                if name.lower().endswith(('.gcode','.gcode.3mf')) or name=='Metadata/slice_info.config':continue
                z.writestr(name,data)
        with sidecar.open('x') as stream:json.dump(registry,stream,indent=2)
        return manifest


def load_manifest(path,plate_number=None):
    with zipfile.ZipFile(path) as z:
        try:manifest=json.loads(z.read(MANIFEST))
        except KeyError:
            sidecar=Path(str(path)+'.ipt.json')
            if not sidecar.exists():raise TowerError('Project has no isolated tower manifest or companion .3mf.ipt.json file. Use the original utility-generated project, or regenerate from the original reference project with a new output filename.')
            manifest=json.loads(sidecar.read_text())
        entries=manifest_entries(manifest)
        if plate_number is not None:entries=[m for m in entries if m.get('plate_number',1)==plate_number]
        if len(entries)!=1:raise TowerError('Select a plate number with --plate to audit its generated tower.')
        manifest=entries[0]
        if not manifest.get('assembly_name'):return manifest
        if manifest.get('format_version',0)>=3:
            types=json.loads(z.read(SETTINGS)).get('filament_type',[])
            for slot,kind in manifest.get('used_materials',{}).items():
                if int(slot)>len(types) or material_key(types[int(slot)-1])!=kind:raise TowerError('Filament material types changed; regenerate the tower.')
            for lane in manifest['lanes']:
                slot=lane['filament_slot']
                if slot>len(types) or material_key(types[slot-1])!=lane['material']:
                    raise TowerError('Filament material types changed; regenerate the tower.')
        config=ET.fromstring(z.read(MODEL_SETTINGS));root=ET.fromstring(z.read(MODEL))
        objects={o.get('id'):o for o in config.findall('object')}
        ids=[oid for oid,o in objects.items() if metadata(o).get('name')==manifest['assembly_name']]
        plates=config.findall('plate')
        plate_index=manifest.get('plate_number',1)-1
        if len(plates)>1:
            if not 0<=plate_index<len(plates):raise TowerError('Tower plate no longer exists.')
            members={metadata(x).get('object_id') for x in plates[plate_index].findall('model_instance')}
            ids=[oid for oid in ids if oid in members]
        items=[i for i in root.findall('./'+Q('build')+'/'+Q('item')) if i.get('objectid') in ids]
        if len(ids)!=1 or len(items)!=1:raise TowerError('Keep exactly one tower assembly on its original plate with its original name.')
        matrix=affine(items[0].get('transform'))
        if any(abs(matrix[i][j]-(1 if i==j else 0))>1e-6 for i in range(3) for j in range(3)):
            raise TowerError('The audit supports moving the assembly in XY, not rotating or scaling it.')
        reader=Project.__new__(Project);reader.objects=objects
        reader.models={n:{o.get('id'):o for o in ET.fromstring(z.read(n)).findall('./'+Q('resources')+'/'+Q('object'))} for n in z.namelist() if n.endswith('.model')}
        points=reader.vertices(MODEL,items[0].get('objectid'),matrix,set())
        offset=manifest.get('plate_offset',[0.,0.])
        points=[(x-offset[0],y-offset[1],z) for x,y,z in points]
        if not points:raise TowerError('Tower assembly has no geometry.')
        b=[min(p[i] for p in points) for i in range(3)]+[max(p[i] for p in points) for i in range(3)]
        old=manifest.get('assembly_bounds',manifest['tower_bounds'])
        if abs(b[3]-b[0]-(old[2]-old[0]))>.01 or abs(b[4]-b[1]-(old[3]-old[1]))>.01 or abs(b[2])>.01 or abs(b[5]-manifest['tower_height'])>.01:
            raise TowerError('Tower dimensions/height changed; regenerate rather than editing its parts.')
        dx,dy=round(b[0]-old[0],5),round(b[1]-old[1],5)
        for lane in manifest['lanes']:
            lane['bounds']=[v+(dx if i%2==0 else dy) for i,v in enumerate(lane['bounds'])]
        manifest['tower_bounds']=[v+(dx if i%2==0 else dy) for i,v in enumerate(manifest['tower_bounds'])]
        if 'assembly_bounds' in manifest:manifest['assembly_bounds']=[v+(dx if i%2==0 else dy) for i,v in enumerate(old)]
        manifest['origin']=[manifest['origin'][0]+dx,manifest['origin'][1]+dy]
        return manifest

def audit(gcode,manifest,min_volume=None):
    """Conservative checker for plain Orca G-code and literal T0..T11 selections.

    No motion/macro commands are inserted or changed. Unknown/unsupported motion
    is rejected rather than silently declared safe. This is not collision simulation.
    """
    min_volume=manifest.get('purge_volume',5.) if min_volume is None else min_volume
    if not math.isfinite(min_volume) or min_volume<=0:raise TowerError('Minimum priming volume must be positive.')
    lanes=manifest['lanes'];allowed={s-1 for s in manifest.get('used_filament_slots',[])} or {x['tool'] for x in lanes};petg=manifest.get('frame_tool',manifest.get('petg_tool'));tb=manifest['tower_bounds']
    errors=[];warnings=[];layer=None;seen={};layers=set();xy=None;z=0.;tool=None;epos=0.;relative=False;absolute_xyz=True;primed=0.;pending=False
    max_tower_z=0.;checks=0;toolchanges=0;reference_seen={};frame_seen=set();tower_visits=set()
    strict=manifest.get('format_version',0)>=3
    first_xy_pending=False;first_extrusion_pending=False;pickup_line=None
    first_xy_checks=0;first_extrusion_checks=0;feature=None
    path_checks=manifest.get('priming_path_checks',False)
    path_width=None;path_height=None;last_deposit=None;deposited=set();path_layer=None
    flow_ratios=manifest.get('filament_flow_ratios',['1']*MAX_TOOLS)
    if not isinstance(flow_ratios,list):flow_ratios=[flow_ratios]*MAX_TOOLS
    brim=manifest.get("brim_width",0.)
    brim_bounds=[tb[0]-brim,tb[1]-brim,tb[2]+brim,tb[3]+brim]
    def brim_layer():return brim>0 and layer is not None and layer<=manifest.get("brim_height",manifest.get("first_layer_height",.2))+.001
    def reinforcement_layer():return layer is not None and any(layer<=g['top_z']+.001 for g in manifest.get('gussets',[]))
    def frame_owner():return schedule.get(layer,{}).get('frame_tool',petg)
    def destination_bounds():return brim_bounds if (brim_layer() or reinforcement_layer()) and tool==frame_owner() else tb
    schedule={round(row['z'],5):row for row in manifest.get('layer_schedule') or []}
    def fail(line,msg):
        if len(errors)<100:errors.append(f'Line {line}: {msg}')
    def inside(p,b,tol=.03):return b[0]-tol<=p[0]<=b[2]+tol and b[1]-tol<=p[1]<=b[3]+tol
    def crosses_interior(p,q,b):
        low,high=0.,1.
        for axis in (0,1):
            lo=b[axis]+.05;hi=b[axis+2]-.05;delta=q[axis]-p[axis]
            if abs(delta)<1e-12:
                if not lo<p[axis]<hi:return False
            else:
                aa,bb=sorted(((lo-p[axis])/delta,(hi-p[axis])/delta))
                low=max(low,aa);high=min(high,bb)
                if high<=low:return False
        return True
    diameters=manifest.get('filament_diameters',['1.75']*MAX_TOOLS)
    if not isinstance(diameters,list):diameters=[diameters]*MAX_TOOLS
    def filament_area(tool):
        diameter=float(diameters[min(tool,len(diameters)-1)])
        if not math.isfinite(diameter) or diameter<=0:raise TowerError('Invalid filament diameter in manifest.')
        return math.pi*(diameter/2)**2
    with open(gcode,encoding='utf-8',errors='replace') as stream:
        for lineno,line in enumerate(stream,1):
            if line.startswith('; Z:') or line.startswith(';Z:'):
                try:
                    layer=round(float(line.split(':',1)[1].strip()),5)
                    if layer<=manifest['tower_height']+.025:layers.add(layer)
                except ValueError:fail(lineno,'Unrecognized layer-height comment.')
            for label in ('WIDTH','HEIGHT'):
                measure=re.match(r'\s*;\s*'+label+r'\s*:\s*([0-9.]+)',line)
                if measure:
                    if label=='WIDTH':path_width=float(measure[1])
                    else:path_height=float(measure[1])
            tag=re.match(r'\s*;\s*(?:FEATURE|TYPE)\s*:\s*(.*?)\s*$',line,re.IGNORECASE)
            if tag:feature=tag[1].lower()
            code=line.split(';',1)[0].strip()
            if not code:continue
            match=re.fullmatch(r'T(\d+)',code)
            if match:
                new=int(match.group(1))
                if new not in allowed:fail(lineno,f'T{new} has no assigned tower section.')
                if new!=tool:
                    if strict and tool is not None and primed<min_volume:fail(lineno,f'T{tool} was dropped after only {primed:.2f} mm³ tower priming; need {min_volume:.2f}.')
                    if first_xy_pending or first_extrusion_pending:
                        fail(lineno,f'Pickup at line {pickup_line} was not followed by a verified tower visit and extrusion before the next pickup.')
                    toolchanges+=1;primed=0.;pending=True;last_deposit=None
                    first_xy_pending=True;first_extrusion_pending=True;pickup_line=lineno
                tool=new;continue
            command=code.split()[0]
            if command=='EXCLUDE_OBJECT_START' and first_extrusion_pending:
                obj=re.search(r'\bNAME=([^\s]+)',code)
                if obj and not obj[1].strip('"').startswith('IPT_'):
                    fail(lineno,f'Model/support object selected before tower extrusion after pickup at line {pickup_line}.')
            if command=='M82':relative=False;continue
            if command=='M83':relative=True;continue
            if command=='G90':absolute_xyz=True;continue
            if command=='G91':absolute_xyz=False;continue
            args={k:float(v) for k,v in re.findall(r'([XYZEF])\s*(-?(?:\d+(?:\.\d*)?|\.\d+))',code)}
            if command=='G92':
                if 'E' in args:epos=args['E']
                if 'X' in args or 'Y' in args:fail(lineno,'XY coordinate reset is unsupported.')
                continue
            if command in ('G2','G3'):
                if 'E' in args:fail(lineno,'Arc moves with extrusion are not audited; disable arc fitting before export.');continue
                command='G0'
            if command not in ('G0','G1'):continue
            if not absolute_xyz and ('X' in args or 'Y' in args):fail(lineno,'Relative XY motion is unsupported.');continue
            previous=xy
            if 'X' in args or 'Y' in args:
                xy=(args.get('X',xy[0] if xy else 0.),args.get('Y',xy[1] if xy else 0.))
                if first_xy_pending:
                    first_xy_checks+=1;first_xy_pending=False
                    if not inside(xy,destination_bounds()):fail(lineno,f'First XY destination after T{tool} pickup at line {pickup_line} is outside the prime tower.')
            z=args.get('Z',z) if absolute_xyz else z+args.get('Z',0.)
            e=args.get('E',0 if relative else epos);de=e if relative else e-epos
            if 'E' in args:epos=e if not relative else epos+e
            if de>0 and previous is not None and xy is not None and math.dist(previous,xy)>1e-7 and first_extrusion_pending:
                first_extrusion_checks+=1;first_extrusion_pending=False
                if not (inside(previous,destination_bounds()) and inside(xy,destination_bounds())):
                    fail(lineno,f'First extrusion path after T{tool} pickup at line {pickup_line} is outside the prime tower (model/support or other path first).')
            if de<=0 or previous is None or xy is None or math.dist(previous,xy)<1e-7 or layer is None:
                if de<0 or previous!=xy:last_deposit=None
                continue
            if tool is None:fail(lineno,'Extrusion before an explicit Tn tool selection.');continue
            volume=de*filament_area(tool)
            if (brim_layer() or reinforcement_layer()) and (feature in ("brim","skirt/brim") or (manifest.get("brim_geometry") and not (inside(previous,tb) and inside(xy,tb)))) and inside(previous,brim_bounds) and inside(xy,brim_bounds):
                if tool!=frame_owner():fail(lineno,"Tower outer brim must use the assigned frame tool.")
                expected=schedule.get(layer,{}).get('tools',[lane['tool'] for lane in lanes])
                for index,lane in enumerate(lanes):
                    if crosses_interior(previous,xy,lane['bounds']):
                        # A shell donor can merge its own solid lane base with
                        # its brim on the same layer; other ownership stays forbidden.
                        if expected[index]!=tool:fail(lineno,'Outer brim crosses a section assigned to another tool.')
                        else:seen.setdefault(layer,set()).add(index)
                tower_visits.add((layer,tool))
                primed+=volume
                continue
            touched=[lane for lane in lanes if inside(previous,lane['bounds']) or inside(xy,lane['bounds'])]
            whole=next((lane for lane in lanes if inside(previous,lane['bounds']) and inside(xy,lane['bounds'])),None)
            in_tower=inside(previous,tb) and inside(xy,tb)
            if in_tower:
                row=schedule.get(layer)
                if schedule and row is None:fail(lineno,'Tower layer does not match the donor schedule; regenerate from the current reference slice.')
                expected=row['tools'] if row else [lane['tool'] for lane in lanes]
                for index,lane in enumerate(lanes):
                    if expected[index]!=tool and crosses_interior(previous,xy,lane['bounds']):
                        fail(lineno,f'T{tool} crosses the interior of section for T{lane["tool"]}.')
                if path_checks and whole and layer>1.2:
                    if layer!=path_layer:deposited.clear();path_layer=layer;last_deposit=None
                    if abs(z-layer)>.002:fail(lineno,'Priming section extrudes below/above its layer; disable scarf seams on the tower.')
                    direction=(xy[0]-previous[0],xy[1]-previous[1])
                    if last_deposit and last_deposit[0]==previous:
                        v=last_deposit[1]
                        cosine=sum(a*b for a,b in zip(v,direction))/(math.hypot(*v)*math.hypot(*direction))
                        if math.degrees(math.acos(max(-1.,min(1.,cosine))))>60:
                            fail(lineno,'Sharp extrusion reversal in a priming section.')
                    last_deposit=(xy,direction)
                    key=(tool,tuple(sorted((previous,xy))))
                    if key in deposited:fail(lineno,'Repeated extrusion over the same priming path.')
                    deposited.add(key)
                    if pending and primed<1e-9:
                        if not path_width or not path_height:fail(lineno,'Missing extrusion width/height needed to verify full-flow priming start.')
                        else:
                            flow=float(flow_ratios[min(tool,len(flow_ratios)-1)])
                            expected_volume=(path_width*path_height-(1-math.pi/4)*path_height**2)*math.hypot(*direction)*flow
                            if expected_volume<=0 or (not .8<=volume/expected_volume<=1.2 and abs(volume-expected_volume)>2e-5*filament_area(tool)):
                                fail(lineno,'Priming starts with tapered or excessive extrusion rather than normal flow.')
                else:last_deposit=None
                if whole:
                    index=lanes.index(whole)
                    if expected[index]!=tool:fail(lineno,f'T{tool} extrudes in section for T{whole["tool"]}; expected T{expected[index]}.')
                    else:seen.setdefault(layer,set()).add(index)
                elif touched and tool!=frame_owner():
                    # Adjacent donor sections may be sliced as one continuous
                    # region. Accept only a rectangle wholly owned by this tool.
                    groups=[];axis=0 if manifest.get('placement_rotation')==90 else 1;other=1-axis
                    for index,lane in sorted(enumerate(lanes),key=lambda pair:pair[1]['bounds'][axis]):
                        if expected[index]!=tool:continue
                        b=lane['bounds']
                        if groups and all(abs(groups[-1][0][a]-b[a])<1e-6 for a in (other,other+2)) and abs(groups[-1][0][axis+2]-b[axis])<1e-6:
                            groups[-1][0][axis+2]=b[axis+2];groups[-1][1].append(index)
                        else:groups.append((list(b),[index]))
                    group=next((g for g in groups if inside(previous,g[0]) and inside(xy,g[0])),None)
                    if group:
                        for index in group[1]:
                            if crosses_interior(previous,xy,lanes[index]['bounds']):seen.setdefault(layer,set()).add(index)
                    else:fail(lineno,'Material extrusion crosses outside sections assigned to this tool.')
                elif tool!=frame_owner():fail(lineno,'Outer frame/connections must use the assigned frame tool.')
                elif not touched:frame_seen.add(layer)
                if layer>manifest['tower_height']+.001:fail(lineno,'Tower extends beyond the last required priming layer.')
                tower_visits.add((layer,tool))
                primed+=volume;max_tower_z=max(max_tower_z,layer)
            else:
                if feature not in ('prime tower','wipe tower','skirt','brim','skirt/brim','custom'):
                    if layer<=manifest['tower_height']+.001 and (layer,tool) not in tower_visits and tool not in reference_seen.get(layer,()):
                        fail(lineno,f'T{tool} printed model/support before the tower on layer Z={layer:g}.')
                    reference_seen.setdefault(layer,set()).add(tool)
                if pending:
                    checks+=1
                    if primed<min_volume:fail(lineno,f'T{tool} reaches the reference after only {primed:.2f} mm³ priming; need {min_volume:.2f}.')
                    pending=False
    if strict and tool is not None and primed<min_volume:
        errors.append(f'Final pickup received only {primed:.2f} mm³ tower priming; need {min_volume:.2f}.')
    if first_xy_pending or first_extrusion_pending:
        errors.append(f'Final pickup at line {pickup_line} has no verified tower visit and extrusion.')
    if checks==0:errors.append('No post-pickup reference extrusion was checked.')
    if not seen:errors.append('No tower-section extrusion detected; require standard Orca ; Z: layer comments.')
    # The last planned span may extend past the mesh to cover its partial top.
    # It is not itself evidence that Orca will emit an additional print layer.
    required_schedule={zz for zz in schedule if zz<=manifest['tower_height']+.025}
    for zz in sorted(layers | required_schedule):
        required={i for i,lane in enumerate(lanes) if zz<=lane.get('height',manifest['tower_height'])+.001}
        missing=required-seen.get(zz,set())
        if missing:errors.append(f'Layer Z={zz}: missing tower sections for '+', '.join('T'+str(lanes[x]['tool']) for x in sorted(missing)))
    if max_tower_z+0.025<manifest['tower_height']:
        errors.append(f'Tower reaches Z={max_tower_z:.3f}, below requested {manifest["tower_height"]:.3f}.')
    if strict:
        for zz in sorted({z for z in required_schedule if not schedule[z].get('frame_omitted')}-frame_seen):errors.append(f'Layer Z={zz}: missing outer-frame extrusion.')
        expected_reference=manifest.get('reference_layer_tools')
        if expected_reference is not None:
            expected={round(float(z),5):set(ts) for z,ts in expected_reference.items() if ts}
            if expected!=reference_seen:errors.append('Model/support layer heights or tool assignments changed from the reference slice. Regenerate the tower.')
    warnings.append('Checks explicit Tn commands and configured filament diameters. Does not evaluate firmware macro effects, collision clearance, or physical extrusion quality.')
    return {'passed':not errors,'errors':errors,'warnings':warnings,'layers_with_sections':len(seen),
            'tool_changes':toolchanges,'pickup_checks':checks,
            'first_destination_checks':first_xy_checks,'first_extrusion_checks':first_extrusion_checks,
            'minimum_prime_volume_mm3':min_volume,'max_tower_z':max_tower_z}

def gui():
    from tower_wizard import serve
    serve()

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command')
    g=sub.add_parser('generate',help='Add an adaptive tower to a COPY of a saved Orca project')
    g.add_argument('project');g.add_argument('--output',required=True);g.add_argument('--filaments',type=lambda s:list(map(int,s.split(','))))
    g.add_argument('--origin',type=float,nargs=2);g.add_argument('--clearance',type=float,default=2)
    g.add_argument('--reference-gcode',required=True,help='Original reference-only slice; required for peak usage, material lifetimes, and final-change height')
    g.add_argument('--slicer-branch',choices=('mainline','snapmaker'),default='mainline')
    g.add_argument('--plate',type=int,help='1-based plate number in a multi-plate project')
    g.add_argument('--width',type=float,default=30.);g.add_argument('--rib-size',type=float,default=5.)
    g.add_argument('--purge-volume',type=float,default=5.);g.add_argument('--brim-width',type=float,default=5.);g.add_argument('--brim-thickness',type=float,default=.6)
    g.add_argument('--support-slot',type=int);g.add_argument('--frame-slot',type=int,help='Explicit used rigid filament slot for outer walls/ribs; required unless the plate needs no tower')
    a=sub.add_parser('audit',help='Check exported G-code without changing it')
    a.add_argument('--plate',type=int,help='Plate whose exported G-code is being audited');a.add_argument('--project',required=True);a.add_argument('--min-volume',type=float);a.add_argument('--report');a.add_argument('gcode')
    sub.add_parser('gui',help='Choose a project and output using file dialogs')
    args=parser.parse_args(argv)
    try:
        if args.command in (None,'gui'):gui();return 0
        if args.command=='generate':
            if Path(args.project).resolve()==Path(args.output).resolve():raise TowerError('The original project cannot be overwritten.')
            result=Project(args.project,args.plate,args.slicer_branch).generate(args.output,args.filaments,args.origin,args.clearance,args.reference_gcode,args.width,args.rib_size,args.purge_volume,args.support_slot,args.frame_slot,args.brim_width,args.brim_thickness)
            print(json.dumps(result,indent=2));return 0
        result=audit(args.gcode,load_manifest(args.project,args.plate),args.min_volume)
        if args.report:Path(args.report).write_text(json.dumps(result,indent=2))
        print(json.dumps(result,indent=2));return 0 if result['passed'] else 2
    except (TowerError,OSError,ValueError,ET.ParseError,zipfile.BadZipFile) as e:
        print('Isolated Prime Tower: '+str(e),file=sys.stderr);return 2
if __name__=='__main__':sys.exit(main())
