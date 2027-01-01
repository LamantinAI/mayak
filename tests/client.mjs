// Exercise the generated TypeScript against an actual loopback server (Node >= 22.12).
import { createServer } from 'node:http'
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'
const api = await import(pathToFileURL(process.argv[2]))
const paths = []
const statuses = [200,204,205,404,422,502]
const server = createServer((req,res)=>{
  paths.push(req.method+' '+req.url)
  const status = statuses.shift()
  if(status!==502) res.setHeader('X-Request-ID','probe')
  res.writeHead(status,{'Content-Type':status===200?'application/json':'text/plain'})
  res.end(status===200?'{"id":42}':status===404?'missing':'')
})
await new Promise(r=>server.listen(0,'127.0.0.1',r))
const send=globalThis.fetch
globalThis.fetch=(path,init)=>send(new URL(path,'http://127.0.0.1:'+server.address().port),init)
const result=[]
try {
  for(const status of [...statuses]) {
    try {
      const row = status===200 ? await api.list({'item-id':42},{q:'А /+?&',active:false,limit:0,tag:['','Б'],optional:undefined}) : await api.remove()
      result.push([row.status,row.data,row.requestId])
    } catch(e) { result.push(e instanceof SyntaxError ? 'SyntaxError':e.message) }
  }
  console.log(JSON.stringify({paths,result}))
  assert.equal(paths[0],'GET /api/items/42?'+new URLSearchParams([['active','false'],['limit','0'],['q','А /+?&'],['tag',''],['tag','Б']]))
  assert.deepEqual(result,[[200,{id:42},'probe'],...[204,205,404,422].map(s=>[s,null,'probe']),'HTTP 502'])
} finally { server.close() }
