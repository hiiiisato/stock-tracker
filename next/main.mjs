import universe from './universe.json';
import {tick} from './schedule.mjs';
import {audit} from './audit.mjs';
export default {async scheduled(event,env){
 const stamp=event.scheduledTime;
 const clock=new Date(stamp).toISOString().slice(11,16);
 if(clock==='07:00'||clock==='07:03')return audit(env.DB,stamp);
 return tick(env.DB,universe,stamp);
}};
