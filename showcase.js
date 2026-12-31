const jwt = require('jsonwebtoken')
const {ObjectId} = require('mongodb')

function background(a){
  if(!a||!Number.isInteger(a.pattern)||a.pattern<0||a.pattern>9||
    typeof a.color!=='string'||!/^#[0-9a-f]{6}$/i.test(a.color)||
    !Number.isInteger(a.intensity)||a.intensity<0||a.intensity>100)return null
  if(a.image&&(typeof a.image!=='string'||!/^https:\/\/(?:ucarecdn\.com|[a-z0-9-]+\.ucarecd\.net)\/[a-f0-9-]{36}\/?$/i.test(a.image)))return null
  return {pattern:a.pattern,color:a.color,intensity:a.intensity,image:a.image||null}
}

module.exports = function mountShowcase(app, db) {
  const settings = db.collection('catalogueSettings')
  const images = db.collection('catalogueImages')
  const validId = id => typeof id === 'string' && /^[a-f0-9]{24}$/.test(id)
  const wrap = fn => (req,res,next) => fn(req,res,next).catch(next)
  const admin = wrap(async (req,res,next) => {
    let id
    try {
      const token = req.get('authorization')?.match(/^Bearer (.+)$/)?.[1]
      id = jwt.verify(token,process.env.JWT_SECRET,{algorithms:['HS256']}).id
    } catch { return res.sendStatus(401) }
    if (!validId(id) || !await db.collection('users').findOne({_id:new ObjectId(id),role:'admin'},{projection:{_id:1}})) return res.sendStatus(403)
    next()
  })
  app.get('/showcase',wrap(async (_,res)=>{
    res.set('Cache-Control','no-store').json(await settings.findOne({_id:'home'},{projection:{_id:0}}) || {version:0})
  }))
  // Read previously published local artwork. New images go directly to Uploadcare.
  app.get('/showcase/cases',admin,wrap(async(req,res)=>{
    const cases=db.collection('cases')
    const {ids,q}=req.query
    if(typeof ids==='string'){
      const keys=ids.split(',').filter(validId).slice(0,30)
      const found=await cases.find({_id:{$in:keys.map(k=>new ObjectId(k))}}).toArray()
      return res.json(keys.map(key=>found.find(i=>String(i._id)===key)).filter(Boolean))
    }
    const filter={}
    if(typeof q==='string'&&q.trim()){
      const escaped=q.trim().slice(0,100).replace(/[.*+?^\${}()|[\]\\]/g,'\\$&')
      filter.name={$regex:escaped,$options:'i'}
    }
    if(req.query.initial==='1')filter['skins.0']={$exists:true}
    if(validId(req.query.after))filter._id={$gt:new ObjectId(req.query.after)}
    res.json(await cases.find(filter,{projection:{name:1,image:1,casePrice:1}})
      .sort(req.query.initial==='1'?{$natural:1}:{_id:1}).limit(req.query.initial==='1'?3:24).toArray())
  }))
  app.get('/showcase/images/:id',wrap(async (req,res)=>{
    const image=validId(req.params.id)&&await images.findOne({_id:new ObjectId(req.params.id)})
    if(!image)return res.sendStatus(404)
    res.set({'Content-Type':'image/webp','X-Content-Type-Options':'nosniff','Cache-Control':'public,max-age=31536000,immutable'}).send(Buffer.from(image.data.buffer))
  }))
  app.put('/showcase',admin,wrap(async (req,res)=>{
    const {version,slides,art,visuals={}}=req.body||{}
    if(!Number.isSafeInteger(version)||version<0||!Array.isArray(slides)||slides.length>30||
       !art||typeof art!=='object'||Array.isArray(art))return res.sendStatus(400)
    if(!visuals||typeof visuals!=='object'||Array.isArray(visuals))return res.sendStatus(400)
    const keys=[...new Set([...slides,...Object.keys(art),...Object.keys(visuals)])]
    const cases=await db.collection('cases').find({_id:{$in:keys.filter(validId).map(k=>new ObjectId(k))}},
      {projection:{'skins._id':1}}).toArray()
    const targets=new Set([...cases.map(c=>String(c._id)),'roulette','blackjack','battles'])
    if(keys.some(key=>!targets.has(key))||new Set(slides).size!==slides.length)return res.sendStatus(400)
    const clean={},options={}
    for(const [key,a] of Object.entries(art)){
      const legacy=validId(a?.image)
      const checked=background(legacy?{...a,image:null}:a)
      if(!checked)return res.sendStatus(400)
      if(legacy){
        if(!await images.findOne({_id:new ObjectId(a.image)},{projection:{_id:1}}))return res.sendStatus(400)
        checked.image=a.image
      }
      clean[key]=checked
    }
    for(const [key,v] of Object.entries(visuals)){
      const item=cases.find(c=>String(c._id)===key)
      if(!item||!['case','skins','auto'].includes(v?.mode))return res.sendStatus(400)
      const picks=v.mode==='skins'?v.picks:[]
      if(!Array.isArray(picks)||picks.length>3||(v.mode==='skins'&&!picks.length)||
        new Set(picks).size!==picks.length||picks.some(id=>!item.skins.some(s=>String(s._id)===id)))return res.sendStatus(400)
      options[key]={mode:v.mode,picks}
    }
    const value={version:version+1,slides,art:clean,visuals:options}
    try {
      const result=await settings.updateOne({_id:'home',version},{$set:value},{upsert:version===0})
      if(!result.matchedCount&&!result.upsertedCount)return res.sendStatus(409)
    } catch(err){if(err.code===11000)return res.sendStatus(409);throw err}
    res.json(value)
  }))
  return {admin,background}
}
