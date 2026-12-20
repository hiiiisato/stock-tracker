const encoder=new TextEncoder();
const key=secret=>crypto.subtle.importKey('raw',encoder.encode(secret),{name:'HMAC',hash:'SHA-256'},false,['sign','verify']);
const message=(cookie,time)=>encoder.encode('journal-v1:'+cookie+':'+time);
export async function grant(secret,session,now){
 const until=String(now+600);
 const bytes=await crypto.subtle.sign('HMAC',await key(secret),message(session,until));
 return until+'.'+btoa(String.fromCharCode(...new Uint8Array(bytes)));
}
export async function journal(req,env,session,now,headers){
 const fail=status=>new Response(null,{status,headers});
 const token=/^(\d{10})\.([a-zA-Z0-9+/]{43}=)$/.exec(req.headers.get('x-owner-grant')||'');
 if(!token||+token[1]<=now||+token[1]>now+600||!env.PERSONAL_PEPPER||
  !await crypto.subtle.verify('HMAC',await key(env.PERSONAL_PEPPER),Uint8Array.from(atob(token[2]),c=>c.charCodeAt(0)),message(session,token[1])))return fail(403);
 if(req.method==='GET'){
  const after=new URL(req.url).searchParams.get('after')||'0';
  if(!/^\d{1,9}$/.test(after))return fail(400);
  const {results}=await env.DB.prepare('SELECT seq,payload FROM trial_personal_edits WHERE seq>? ORDER BY seq LIMIT 10').bind(Number(after)).all();
  return Response.json(results,{headers});
 }
 if(req.method!=='POST'||req.headers.get('origin')!==new URL(req.url).origin||req.headers.get('content-type')!=='application/json'||!/^\d{1,5}$/.test(req.headers.get('content-length')))return fail(400);
 const x=await req.json().catch(()=>null);
 if(!Number.isSafeInteger(x?.seq)||x.seq<1||x.seq>999999999||typeof x.payload!=='string'||x.payload.length>94000||!/^[-_a-zA-Z0-9]{40,}$/.test(x.payload))return fail(400);
 const out=await env.DB.prepare('INSERT INTO trial_personal_edits(seq,payload) SELECT ?,? WHERE ?=coalesce((SELECT max(seq) FROM trial_personal_edits),0)+1').bind(x.seq,x.payload,x.seq).run();
 return fail(out.meta.changes===1?204:409);
}
