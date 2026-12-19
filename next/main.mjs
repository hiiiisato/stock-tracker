import universe from './universe.json';
import {tick} from './schedule.mjs';
export default {scheduled(event,env){return tick(env.DB,universe,event.scheduledTime)}};
