const {ObjectId} = require('mongodb')
const jwt = require('jsonwebtoken')
const crypto = require('node:crypto')

// Use MongoDB arithmetic against the current document so simultaneous games
// never write back an obsolete read of the entire balance.
const rounded = delta => ({$round: [{$add: ['$balance', delta]}, 2]})
async function changeBalance(users, id, delta) {
  if (!Number.isFinite(delta)) throw new Error('Invalid virtual chip amount')
  const filter = {_id: new ObjectId(id)}
  if (delta < 0) filter.balance = {$gte: -delta}
  const user = await users.findOneAndUpdate(filter, [{$set:{balance:rounded(delta)}}],
    {returnDocument:'after', projection:{balance:1}})
  return user?.balance ?? null
}

function ownerOnly(req, res, next) {
  try {
    const auth = req.get('Authorization') || ''
    const {id} = jwt.verify(auth.replace(/^Bearer /,''), process.env.JWT_SECRET, {algorithms:['HS256']})
    if (!id || id !== (req.params.userId || req.params.id || req.body?.userId)) return res.sendStatus(403)
    next()
  } catch { res.sendStatus(401) }
}

function mountWallet(app, users, notify) {
  const key = Buffer.from(process.env.WALLET_SERVICE_KEY || '')
  if (key.length < 32) throw new Error('Set WALLET_SERVICE_KEY before starting Node')
  const opts = {returnDocument:'after', projection:{balance:1, blackjackPending:1}}
  app.post('/internal/blackjack/wallet', async (req,res) => {
    res.set('Cache-Control','no-store')
    const supplied = Buffer.from(req.get('X-Wallet-Key') || '')
    if (supplied.length !== key.length || !crypto.timingSafeEqual(key, supplied)) return res.sendStatus(403)
    const {action, id, op, delta} = req.body
    try {
      if (action === 'pending') {
        const rows = await users.find({'blackjackPending.0':{$exists:true}},
          {projection:{blackjackPending:1}}).toArray()
        return res.json(rows.flatMap(row => row.blackjackPending.map(item => ({id:String(row._id),op:item.op}))))
      }
      if (!/^[a-f0-9]{24}$/.test(id)) return res.sendStatus(400)
      const _id = new ObjectId(id)
      if (action === 'balance') {
        const user = await users.findOne({_id},{projection:{balance:1}})
        return user ? res.json({balance:user.balance}) : res.sendStatus(404)
      }
      if (!/^[a-f0-9-]{36}$/.test(op)) return res.sendStatus(400)
      if (action === 'prepare') {
        if (!Number.isSafeInteger(delta) || Math.abs(delta)>2147483647) return res.sendStatus(400)
        // Debit immediately. Keep credits unavailable until SQL confirms settlement.
        const filter = {_id, 'blackjackPending.op':{$ne:op}}
        if (delta < 0) filter.balance = {$gte:-delta}
        const user = await users.findOneAndUpdate(filter, [
          {$set:{balance:rounded(Math.min(delta,0)), blackjackPending:{
            $concatArrays:[{$ifNull:['$blackjackPending',[]]},[{op,delta}]]
          }}}
        ],opts)
        if (!user) return res.sendStatus(409)
        return res.json({balance:user.balance})
      }
      if (!['commit','cancel'].includes(action)) return res.sendStatus(400)
      const prior = await users.findOne({_id,'blackjackPending.op':op},{projection:{'blackjackPending.$':1}})
      if (!prior) return res.json({finished:true})
      const change = prior.blackjackPending[0].delta
      const adjustment = action === 'commit' ? Math.max(0,change) : Math.max(0,-change)
      // A repeated finish cannot apply a payout or refund twice.
      const user = await users.findOneAndUpdate({_id,'blackjackPending.op':op}, [
        {$set:{balance:rounded(adjustment),blackjackPending:{
          $filter:{input:'$blackjackPending',as:'item',cond:{$ne:['$$item.op',op]}}
        }}}
      ],opts)
      if (user) notify([id], {type:'updateBalance',newBalance:user.balance})
      return res.json({finished:true})
    } catch (e) {
      console.error('Virtual wallet request failed', e.message)
      return res.sendStatus(503)
    }
  })
}
module.exports = {changeBalance, ownerOnly, mountWallet}
