"""Plate-specific material areas and per-layer ownership, independent of meshes."""
def plan_areas(layers,materials,frame_slot,height):
    groups={}
    for slot,kind in sorted(materials.items()):groups.setdefault(kind,[]).append(slot-1)
    frame_type=materials[frame_slot]
    areas=[]
    for kind,tools in sorted(groups.items(),key=lambda item:(item[0]==frame_type,item[0])):
        prime_tools=[t for t in tools if t!=frame_slot-1]
        peak=max(len(set(used)&set(prime_tools)) for used in layers.values())
        count=peak
        if not count:continue
        representatives=prime_tools
        for index in range(count):
            areas.append({'material':kind,'tool':representatives[index%len(representatives)],'tools':tools,'height':0.})
    # All lanes span the box width. Prefer the lanes nearest its two end walls
    # along the stacking axis; ties retain the lower index deterministically.
    priorities={kind:sorted((i for i,a in enumerate(areas) if a['material']==kind),
                           key=lambda i:(min(i,len(areas)-1-i),i)) for kind in groups}
    remaining={kind:0 for kind in groups};demands={}
    for z,used in sorted(layers.items(),reverse=True):
        for kind,tools in groups.items():
            remaining[kind]=max(remaining[kind],len((set(used)&set(tools))-{frame_slot-1}))
        demands[z]=dict(remaining)
    first=min(layers)
    for z in sorted(layers):
        if z>height+1e-5:break
        for kind,indices in priorities.items():
            count=demands[z][kind]
            if z==first:count=len(indices) # Preserve the full initial footprint.
            for i in indices[:count]:areas[i]['height']=z
    previous=[a['tool'] for a in areas];schedule=[];lo=0.
    for z,used in sorted(layers.items()):
        if z>height+1e-5:break
        if z<=lo:raise ValueError('Invalid reference layer heights.')
        owners=[None]*len(areas)
        for kind,tools in groups.items():
            indices=[i for i,a in enumerate(areas) if a['material']==kind and z<=a['height']+1e-5]
            if not indices:continue
            active=[t for t in used if t in tools and t!=frame_slot-1]
            remaining=list(dict.fromkeys(active))
            for i in indices:
                if previous[i] in remaining:owners[i]=previous[i];remaining.remove(previous[i])
            for tool in remaining:
                i=next(i for i in indices if owners[i] is None);owners[i]=tool
            donor=active[0] if active else (frame_slot-1 if kind==frame_type and frame_slot-1 in used else previous[indices[0]])
            for i in indices:
                if owners[i] is None:owners[i]=donor
                previous[i]=owners[i]
        active_frame=[t for t in used if materials[t+1]==frame_type]
        frame_tool=frame_slot-1 if frame_slot-1 in active_frame or not active_frame else active_frame[0]
        schedule.append({'frame_tool':frame_tool,'z':z,'min_z':lo,'max_z':z,'tools':owners,'reference_tools':used})
        lo=z
    return areas,schedule
