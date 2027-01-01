// Single Render instance. Short-lived grants bridge HttpOnly cookies to the WSS origin.
const {randomBytes}=require('node:crypto')
const jwt=require('jsonwebtoken')
function mountSocketAccess(app) {
  const grants=new Map()
  const origin=process.env.PUBLIC_BASE_URL
  app.post('/api/v1/socket-access',(req,res)=>{
    res.set('Cache-Control','private, no-store')
    if (!origin || req.get('origin')!==origin || req.get('X-Blackjack')!=='socket') return res.sendStatus(403)
    const cookie=req.headers.cookie || ''
    const token=cookie.match(/(?:^|; *)token=([^;]+)/)?.[1]
    try { jwt.verify(token,process.env.JWT_SECRET,{algorithms:['HS256']}) }
    catch { return res.sendStatus(401) }
    if (grants.size>=2000) return res.sendStatus(503)
    const ticket=randomBytes(32).toString('hex')
    grants.set(ticket,{cookie,expires:Date.now()+15000})
    setTimeout(()=>grants.delete(ticket),15000).unref()
    res.json({ticket})
  })
  return function authorize(req) {
    if (!origin || !req.url.startsWith('/ws/')) return true
    // FastAPI checks the worker bearer key before accepting this exact route.
    if (req.url==='/ws/vision-worker') return !req.headers.origin && !!process.env.VISION_WORKER_KEY
    if (req.headers.origin!==origin) return false
    const url=new URL(req.url,'http://localhost')
    if (url.pathname.startsWith('/ws/camera/')) return true
    const ticket=url.searchParams.get('ticket')
    if (!ticket) return !process.env.RENDER
    const grant=grants.get(ticket)
    grants.delete(ticket)
    if (!grant || grant.expires<=Date.now()) return false
    req.headers.cookie=grant.cookie
    url.searchParams.delete('ticket')
    req.url=url.pathname+url.search
    return true
  }
}
module.exports=mountSocketAccess
