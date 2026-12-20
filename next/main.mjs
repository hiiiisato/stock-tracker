import {publishBreadth} from './breadth.mjs';
import universe from './universe.json';
import {tick,size} from './schedule.mjs';
import {audit} from './audit.mjs';
import {nightly} from './analysis.mjs';
export default {async scheduled(event,env){
 const stamp=event.scheduledTime;
 const clock=new Date(stamp).toISOString().slice(11,16);
 if(clock==='07:00'||clock==='07:03')return audit(env.DB,stamp);
 if(clock>='12:00'&&clock<'17:00'){
  const day=new Date(stamp).toISOString().slice(0,10);
  const pos=universe.days.indexOf(day);
  if(pos<1)return;
  const prior=universe.days[pos-1];
  const state=await nightly(env.DB,day,stamp,Math.ceil(universe.codes.length/size),prior);
  if(state==='ready'||(!state&&clock.endsWith('5')))await publishBreadth(env.DB,day,prior);
  return;
 }
 return tick(env.DB,universe,stamp);
}};
