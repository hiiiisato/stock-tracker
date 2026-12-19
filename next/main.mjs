import universe from './universe.json';
import {tick,size} from './schedule.mjs';
import {audit} from './audit.mjs';
import {nightly} from './analysis.mjs';
export default {async scheduled(event,env){
 const stamp=event.scheduledTime;
 const clock=new Date(stamp).toISOString().slice(11,16);
 if(clock==='07:00'||clock==='07:03')return audit(env.DB,stamp);
 if(clock>='12:00'&&clock<'14:00'){
  const day=new Date(stamp+32400000).toISOString().slice(0,10);
  if(universe.days.includes(day))await nightly(env.DB,day,stamp,Math.ceil(universe.codes.length/size));
  return;
 }
 return tick(env.DB,universe,stamp);
}};
