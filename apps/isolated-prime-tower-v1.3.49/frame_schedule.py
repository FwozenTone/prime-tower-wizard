"""Assign closed shell, brim, and gusset slabs to each layer's shell donor."""
import math


def vertical_slab(triangles,top,lo,hi):
    hi=min(top,hi)
    if lo>=hi:return []
    return [tuple((x,y,lo if z==0 else hi) for x,y,z in tri) for tri in triangles]


def clip_convex(triangles,lo,hi):
    """Clip one convex gusset, retaining closed, consistently oriented caps."""
    result=triangles
    for level,above in ((lo,True),(hi,False)):
        if not result:return []
        zs=[p[2] for tri in result for p in tri]
        if above and level<=min(zs) or not above and level>=max(zs):continue
        if above and level>=max(zs) or not above and level<=min(zs):return []
        faces=[];cap=set()
        for tri in result:
            polygon=[]
            for a,b in zip(tri,tri[1:]+tri[:1]):
                ina=a[2]>=level if above else a[2]<=level
                inb=b[2]>=level if above else b[2]<=level
                if ina:polygon.append(a)
                if ina!=inb:
                    t=(level-a[2])/(b[2]-a[2])
                    polygon.append((a[0]+t*(b[0]-a[0]),a[1]+t*(b[1]-a[1]),level))
            polygon=list(dict.fromkeys(tuple(round(v,12) for v in p) for p in polygon))
            for p in polygon:
                if abs(p[2]-level)<1e-10:cap.add(p)
            for i in range(1,len(polygon)-1):faces.append((polygon[0],polygon[i],polygon[i+1]))
        if len(cap)>=3:
            center=tuple(sum(p[k] for p in cap)/len(cap) for k in range(3))
            points=sorted(cap,key=lambda p:math.atan2(p[1]-center[1],p[0]-center[0]),reverse=above)
            for a,b in zip(points,points[1:]+points[:1]):faces.append((center,a,b))
        result=faces
    return result


def split_frame(shell,brim,fins,height,brim_height,schedule):
    spans=[]
    for row in schedule:
        owner=row['frame_tool']+1
        if spans and spans[-1][0]==owner:spans[-1][2]=row['max_z']
        else:spans.append([owner,row['min_z'],row['max_z']])
    meshes={}
    for owner,lo,hi in spans:
        mesh=meshes.setdefault(owner,[])
        mesh.extend(vertical_slab(shell,height,lo,hi))
        mesh.extend(vertical_slab(brim,brim_height,lo,hi))
        for i in range(0,len(fins),8):mesh.extend(clip_convex(fins[i:i+8],lo,hi))
    return meshes
