from app.db import SessionLocal,lock_storage
from app.models import Job,NestingRun
from app.main import create_nesting,NestingConfig
from unittest.mock import patch
from collections import Counter

def stats(layouts):
 area=0
 for l in layouts:
  pts=[p for part in l['parts'] for g in part['geometry'] for p in g['outer']]
  x,y=map(max,zip(*pts));area+=x*y
  print(l['sheet_number'],l['thickness_mm'],len(l['parts']),round(x),round(y),round(l['component_area_mm2']/x/y,2),Counter(round(p['rotation']) for p in l['parts']).most_common(4),flush=True)
 print('occupied rectangles',round(area),'stock area',sum(l['sheet_width_mm']*l['sheet_length_mm'] for l in layouts),flush=True)
 return area
if __name__=="__main__":
 with SessionLocal() as db:
  j=db.query(Job).filter(Job.id.like("85f%")).one()
  old=db.query(NestingRun).filter_by(job_id=j.id).order_by(NestingRun.created_at.desc()).first()
  options=dict(old.config)
  options.pop("layout_version",None)
  with patch.object(db,"commit"):
   result=create_nesting(j.id,NestingConfig(**options),db)
  before=stats(old.layouts)
  after=stats(result['layouts'])
  print(result['summary']['placed_count'],result['summary']['sheet_count'],flush=True)
  def counts(layouts):
   return Counter(p["drawing_id"] for l in layouts for p in l["parts"])
  if counts(old.layouts)==counts(result['layouts']) and result['summary']['total_area_mm2']<=old.summary['total_area_mm2'] and after<before:
   db.rollback()
   print("Verified",flush=True)
