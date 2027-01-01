const {ObjectId} = require('mongodb')
const {randomInt} = require('node:crypto')
const {ownerOnly} = require('./wallet')
const sleep = ms => new Promise(resolve=>setTimeout(resolve,ms))
const cents = v => Math.round(v*100)
const validId = id => typeof id==='string' && /^[a-f0-9]{24}$/.test(id)
const check = (condition,message) => {
  if(!condition) throw Object.assign(new Error(message),{status:400})
}
const route = fn => async(req,res)=>{
  try { res.json(await fn(req)) }
  catch(e) {
    if(!e.status) console.error('Battle',e)
    res.status(e.status||500).json({message:e.status?e.message:'Błąd bitwy'})
  }
}
function draw(items){
  let value=randomInt(2**32)/2**32 * items.reduce((sum,item)=>sum+item.chance,0)
  return items.find(item=>(value-=item.chance)<0) || items.at(-1)
}

// Store integer totals for comparisons, including team and shared modes.
function awards(b){
  const totals=b.users.map((_,i)=>b.rolledSkins.reduce((sum,row)=>sum+cents(row[i].price),0))
  const teams=b.mode==='2v2'?[[0,2],[1,3]]:totals.map((_,i)=>[i])
  const scores=teams.map(team=>team.reduce((sum,i)=>sum+totals[i],0))
  const target=b.type==='Crazy'?Math.min(...scores):Math.max(...scores)
  const tied=teams.filter((_,i)=>scores[i]===target)
  const winners=b.type==='Razem'?totals.map((_,i)=>i):tied[randomInt(tied.length)]
  const sum=totals.reduce((a,v)=>a+v,0)
  const prizes=b.users.map((_,i)=>{
    const rank=winners.indexOf(i)
    if(rank>=0 && winners.length===1)return b.rolledSkins.flat()
    const share=rank<0?Math.round(b.battleCost):Math.floor(sum/winners.length)+Number(rank<sum%winners.length)
    return share?[{name:'Balance',price:share/100,rarity:'Money',image:'/difference_money.png'}]:[]
  })
  return {totals,winners,isTie:b.type!=='Razem' && tied.length>1,prizes}
}

module.exports=async({app,db,broadcast,notify,boost,publishWins})=>{
  const history=db.collection('battlesHistory'), users=db.collection('users'), cases=db.collection('cases')
  const inventory=db.collection('inventory'), ledger=db.collection('Transakcje')
  const projection={username:1,profileImage:1,level:1}
  const signal=b=>broadcast({action:'battleChanged',id:b.visibility==='Publiczny'?b._id:null})
  const balance=(id,value)=>notify([String(id)],{type:'updateBalance',newBalance:value})
  const findBattle=async id=>{
    check(validId(id),'Nieprawidłowy link')
    const b=await history.findOne({_id:new ObjectId(id),version:2})
    check(b,'Ta bitwa wygasła lub nie istnieje.')
    return b
  }
  const routeId=b=>'/battles/'+b._id
  const list=filter=>history.find({version:2,...filter},{projection:{plan:0,rolledSkins:0,prizes:0}})
    .sort({_id:-1}).limit(80).toArray()
  app.get('/battles',route(async()=>({battles:await list({visibility:'Publiczny',state:{$in:['created','ready','rolling']}})})))
  app.get('/my-battles/:userId',ownerOnly,route(async req=>({battles:await list({'users._id':req.params.userId,state:'finished','rolledSkins.0':{$exists:true},users:{$not:{$elemMatch:{$eq:null}}}})})))
  app.get('/battle/:id',route(async req=>{
    const {plan,...b}=await findBattle(req.params.id)
    if(b.state==='ready')b.remainingMs=Math.max(0,b.startAt-Date.now())
    return b
  }))
  const player=async(id,cost)=>{
    const u=await users.findOne({_id:new ObjectId(id),balance:{$gte:cost}},{projection})
    check(u,'Za mało środków na udział w bitwie.')
    return {...u,_id:id}
  }
  app.post('/createBattle',ownerOnly,route(async req=>{
    const {userId,selectedCases,battleMode:mode,battleVisibility:visibility,battleType:type}=req.body
    const count=new Map([['1v1',2],['1v1v1',3],['1v1v1v1',4],['2v2',4],['2',2],['3',3],['4',4]]).get(mode)
    check(count && ['Publiczny','Prywatny'].includes(visibility) && ['Razem','Standardowy','Crazy'].includes(type)
      && ((type==='Razem')===!mode.includes('v')),'Nieprawidłowy tryb')
    check(Array.isArray(selectedCases)&&selectedCases.length>0&&selectedCases.length<=100&&selectedCases.every(c=>validId(c?._id)),'Wybierz skrzynki')
    const catalog=await cases.find({_id:{$in:selectedCases.map(c=>new ObjectId(c._id))}}).toArray()
    const rounds=selectedCases.map(c=>{
      const item=catalog.find(row=>row._id.equals(c._id))
      check(item?.skins?.length && Number.isFinite(item.casePrice)&&item.casePrice>=0,'Brak skrzynki')
      return {_id:c._id,name:item.name,image:item.image,casePrice:item.casePrice}
    })
    const battleCost=cents(rounds.reduce((sum,c)=>sum+c.casePrice,0))/100
    const b={_id:new ObjectId(),version:2,rounds,battleCost,mode,type,visibility,state:'created',
      users:[await player(userId,battleCost),...Array(count-1).fill(null)],rolledSkins:[]}
    await history.insertOne(b)
    signal(b)
    return {success:true,path:routeId(b)}
  }))

  // Single local Node worker. A seat is claimed once via Mongo compare-and-set.
  async function seat(req,bot){
    const {index,userId}=req.body
    const b=await findBattle(req.params.battleId)
    check(b.state==='created' && Number.isInteger(index) && b.users[index]===null,'Miejsce jest zajęte')
    check(bot?b.users[0]._id===userId:!b.users.some(u=>u?._id===userId),'Nie możesz zająć tego miejsca')
    const name=['Skibidi','Sigma','Bali','Japko'][index-1]
    const entry=bot?{_id:String(new ObjectId()),username:name,profileImage:'/boty/bot'+name+'.png',bot:true,level:1}:await player(userId,b.battleCost)
    const key='users.'+index
    const full=await history.findOneAndUpdate({_id:b._id,state:'created',[key]:null,'users._id':{$ne:entry._id}},
      {$set:{[key]:entry}},{returnDocument:'after'})
    check(full,'Miejsce jest zajęte')
    signal(full)
    const filled=full.users.every(Boolean)
    if(filled) launch(full)
    return {success:true,filled}
  }
  app.post('/joinBattle/:battleId',ownerOnly,route(req=>seat(req,false)))
  app.post('/addBot/:battleId',ownerOnly,route(req=>seat(req,true)))

  // Atomic per-account holds allow a restart or a failed second debit to unwind safely.
  async function cancel(b){
    const key='battleHolds.'+b._id
    for(const u of b.users.filter(u=>u&&!u.bot)){
      const row=await users.findOneAndUpdate({_id:new ObjectId(u._id),[key]:{$exists:true}},
        [{$set:{balance:{$round:[{$add:['$balance',b.battleCost]},2]}}},{$unset:key}],{returnDocument:'after'})
      if(row) balance(u._id,row.balance)
    }
    await history.updateOne({_id:b._id},{$set:{state:'cancelled'}})
    signal(b)
  }
  async function prepare(b){
    const catalog=await cases.find({_id:{$in:b.rounds.map(r=>new ObjectId(r._id))}}).toArray()
    const plan=b.rounds.map(r=>{
      const item=catalog.find(c=>c._id.equals(r._id))
      check(item && item.casePrice===r.casePrice,'Cena uległa zmianie')
      const pool=boost(item.skins)
      check(pool.some(s=>s.chance>0)&&pool.every(s=>Number.isFinite(s.chance)&&s.chance>=0&&Number.isFinite(s.price)&&s.price>=0),'Brak przedmiotów')
      return b.users.map(()=>{const {name,image,rarity,price}=draw(pool);return {name,image,rarity,price}})
    })
    const key='battleHolds.'+b._id
    for(const u of b.users.filter(u=>!u.bot)){
      const row=await users.findOneAndUpdate({_id:new ObjectId(u._id),balance:{$gte:b.battleCost},[key]:{$exists:false}},
        [{$set:{balance:{$round:[{$subtract:['$balance',b.battleCost]},2]}}},{$set:{[key]:'$balance'}}],
        {returnDocument:'after'})
      if(!row)return cancel(b)
      balance(u._id,row.balance)
    }
    await history.updateOne({_id:b._id},{$set:{state:'ready',plan,startAt:Date.now()+3800}})
    signal(b)
  }

  async function allocate(items){
    if(items.length!==1||items[0].rarity!=='Money')return items
    let left=cents(items[0].price)
    const result=[]
    while(left>0 && result.length<10){
      const item=await db.collection('skins').find({price:{$gte:.01,$lte:left/100}}).sort({price:-1}).limit(1).next()
      if(!item)break
      const {price,name,image,rarity}=item
      result.push({price,name,image,rarity})
      left-=cents(price)
    }
    if(left>0)result.push({...items[0],price:left/100})
    return result
  }
  async function settle(b){
    for(const [i,u] of b.users.entries()){
      if(u.bot)continue
      const userId=new ObjectId(u._id),key='battleHolds.'+b._id
      const account=await users.findOne({_id:userId,[key]:{$exists:true}})
      if(!account)continue
      const tx={userId,balance:account.battleHolds[b._id],timestamp:new Date(),action:'Bitwa skrzynek',
        amount:-b.battleCost,destination:routeId(b)}
      await ledger.updateOne({userId,battleId:b._id},{$setOnInsert:tx},{upsert:true})
      for(const skin of b.prizes[i]){
        if(await db.collection('inventoryHistory').findOne({_id:skin._id}))continue
        await inventory.updateOne({_id:skin._id},{$setOnInsert:{...skin,userId,battleId:b._id}},{upsert:true})
      }
      await users.updateOne({_id:userId},{$unset:{[key]:1}})
    }
    await history.updateOne({_id:b._id},{$set:{state:'finished'},$unset:{plan:1}})
    signal(b)
    if(b.visibility==='Publiczny')await publishWins(b.rolledSkins.flatMap((row,i)=>
      row.flatMap((item,j)=>b.users[j].bot?[]:[{item,caseId:b.rounds[i]._id,cost:b.rounds[i].casePrice}])))
  }
  const running=new Set()
  async function launch(initial){
    const id=String(initial._id)
    if(running.has(id))return
    running.add(id)
    try{
      let b=await findBattle(id)
      if(b.state==='created'){
        if(!b.users.every(Boolean))return
        await prepare(b)
        b=await findBattle(id)
      }
      if(b.state==='ready'||b.state==='rolling'){
        await sleep(Math.max(0,b.startAt-Date.now()))
        for(const row of b.plan.slice(b.rolledSkins.length)){
          b.rolledSkins.push(row)
          await history.updateOne({_id:b._id},{$set:{state:'rolling',rolledSkins:b.rolledSkins}})
          signal(b)
          await sleep(3150)
        }
        const result=awards(b)
        result.prizes=await Promise.all(result.prizes.map(async items=>
          (await allocate(items)).map(item=>({...item,_id:new ObjectId()}))))
        Object.assign(b,result,{state:'settling'})
        await history.updateOne({_id:b._id},{$set:{...result,state:'settling'}})
      }
      if(b.state==='settling')await settle(b)
    }catch(error){
      console.error('Battle recovery',id,error.message)
      setTimeout(async()=>{
        try{
          const b=await findBattle(id)
          if(b.state==='created')await cancel(b)
          else await launch(b)
        }catch(e){console.error('Battle retry',id,e.message)}
      },3000)
    }finally{running.delete(id)}
  }
  for(const b of await history.find({version:2,state:{$in:['created','ready','rolling','settling']}}).toArray()){
    if(b.users.every(Boolean)) {
      if(b.state==='created')await cancel(b)
      else launch(b)
    }
  }
}
