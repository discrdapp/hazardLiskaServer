const express = require('express')
const cors = require('cors')
const { WebSocketServer, WebSocket } = require('ws')
const { MongoClient, ServerApiVersion, ObjectId } = require('mongodb')
const jwt = require('jsonwebtoken')
require('dotenv').config()
if(process.env.RENDER === 'true') require('./render-engine.cjs')()

const uri = process.env.MONGO_URI
if (!uri || !process.env.JWT_SECRET || !process.env.WALLET_SERVICE_KEY) {
  console.error('Missing MONGO_URI, JWT_SECRET or WALLET_SERVICE_KEY. For local play run npm run local.')
  process.exit(1)
}

const app = express()
const authorizeSocket = require('./socket-access')(app)
const PORT = process.env.PORT || 5000
const SPIN_INTERVAL = 15000
const SPINNING_TIME = 5000 // 5 seconds for spinning phase

const {mountWallet, changeBalance, ownerOnly} = require('./wallet')
const server = require('node:http').createServer(app)
const wss = new WebSocketServer({noServer:true})
const proxy = require('http-proxy').createProxyServer({
  target:process.env.BLACKJACK_API || 'http://127.0.0.1:8105', ws:true
})
proxy.on('error', (_, req, res) => {
  if (typeof res.writeHead === 'function' && !res.headersSent) res.writeHead(503)
  res.end()
})
// Proxy the untouched body (including uploads), before express.json consumes it.
app.use((req,res,next) => {
  if (process.env.RENDER && req.path.startsWith('/internal/') && !['127.0.0.1','::1','::ffff:127.0.0.1'].includes(req.socket.remoteAddress)) return res.sendStatus(404)
  if (!req.path.startsWith('/api/v1/')) return next()
  res.set('Cache-Control','private, no-store')
  if (/^\/api\/v1\/auth\/(guest|login|register)\/?$/i.test(req.path)) return res.sendStatus(403)
  proxy.web(req,res)
})
server.on('upgrade',(req,socket,head) => {
  if (!authorizeSocket(req)) return socket.destroy()
  if (req.url.startsWith('/ws/')) return proxy.ws(req,socket,head)
  wss.handleUpgrade(req,socket,head, ws => wss.emit('connection',ws,req))
})
app.use(cors(process.env.RENDER ? {origin:process.env.PUBLIC_BASE_URL} : {}))
app.use(express.json())

let currentNumber = 0
let timeToSpin = SPIN_INTERVAL
let lastNumbers = [0]
let bets = []
let spinning = false
let processing = false
let winningBets = [] // Array to store winning bets


// --- In-memory active events store ---
let activeEvents = []



const broadcast = data => {
	const payload = JSON.stringify(data)

	wss.clients.forEach(client => {
		if (client.readyState === WebSocket.OPEN) {
			client.send(payload, err => {
				if (err) {
					console.error('WebSocket send error:', err)
				}
			})
		} else {
			console.warn('Client not ready:', client)
		}
	})
}

let accountStore
wss.on('connection', ws => {
  ws.on('error', () => ws.terminate())
  ws.on('message', async raw => {
    try {
      const { token } = JSON.parse(raw)
      if (!token) return
      const {id} = jwt.verify(token,process.env.JWT_SECRET,{algorithms:['HS256']})
      ws.accountId = id
      const current = await accountStore.findOne({_id:new ObjectId(id)}, {projection:{balance:1}})
      if (current && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({type:'updateBalance',newBalance:current.balance}))
      }
    } catch { ws.close(1008) }
  })
})

const sendMessageToUsers = (ids, message) => {
  const targets = new Set(ids.map(String))
  for (const ws of wss.clients) {
    if (ws.readyState === WebSocket.OPEN && targets.has(ws.accountId)) ws.send(JSON.stringify(message))
  }
}

// Health check endpoint for UptimeRobot
app.get('/health', (req, res) => {
	res.status(200).send('OK')
})

// Connect to MongoDB
const client = new MongoClient(uri, {
	serverApi: {
		version: ServerApiVersion.v1,
		strict: true,
		deprecationErrors: true,
	},
})

async function connectToMongoDB() {
	try {
		await client.connect()
		console.log('Connected to MongoDB')
		const db = client.db('hazardLiska')
		const usersCollection = db.collection('users')
        accountStore = usersCollection
		const inventoryCollection = db.collection('inventory')
		const casesCollection = db.collection('cases')


		require('./accounts')(app, usersCollection)
        const showcase = require('./showcase')(app, db)
        app.use('/admin', showcase.admin)
        mountWallet(app, usersCollection, sendMessageToUsers)

		// Place bet route
		app.post('/bet', async (req, res) => {
			const { token, color } = req.body
            const amount = Number(req.body.amount)
            if (!['red','black','green'].includes(color) || !Number.isFinite(amount)) return res.sendStatus(400)
			try {
				const decoded = jwt.verify(token, process.env.JWT_SECRET)

				const user = await usersCollection.findOne({ _id: new ObjectId(decoded.id) })

				if (spinning) {
					return res.status(400).json({ message: 'The roulette is spinning' })
				}

				if (processing) {
					return res.status(400).json({ message: 'The bets are being processed' })
				}

				if (!user) {
					return res.status(400).json({ message: 'User not found' })
				}

				if (!/^\d+(\.\d{1,2})?$/.test(amount)) {
					return res.status(400).json({ message: 'Amount must have up to two decimal places' })
				}

				if (user.balance < amount) {
					return res.status(400).json({ message: 'Insufficient balance' })
				}

				if (amount <= 0) {
					return res.status(400).json({ message: 'Bet cannot be below 0' })
				}

				const newBalance = await changeBalance(usersCollection,user._id,-amount)
                if (newBalance == null) return res.status(400).json({message:'Insufficient balance'})
                if (spinning || processing) {
                    await changeBalance(usersCollection,user._id,amount)
                    return res.status(409).json({message:'Bets closed'})
                }
                // Check if the user already bet on the same color
				const existingBet = bets.find(bet => bet.userId.equals(user._id) && bet.color === color)

				if (existingBet) {
					// Update the existing bet amount
					existingBet.amount += amount
				} else {
					// Add a new bet
					bets.push({
						userId: user._id,
						color,
						amount,
						username: user.username,
						pfp: user.profileImage,
						level: user.level,
						exp: user.exp,
					})
				}

				

				const updatedUser = await addExp(user._id, amount)

				// Sort bets
				const sortedBets = bets.sort((a, b) => b.amount - a.amount)

				// Single broadcast message
				sendMessageToUsers([user._id.toString()], {
					type: 'updateBalance',
					newBalance: newBalance,
					level: updatedUser.level,
					exp: updatedUser.exp,
				})

				// Broadcast to all connected clients
				broadcast({
					type: 'updateBets',
					bets: sortedBets,
				})

				res.json({ message: 'Bet placed successfully' })
			} catch (error) {
				if (error.name === 'TokenExpiredError') {
					return res.status(401).json({ message: 'Token expired' })
				}
				console.error('JWT verification error:', error.message)
				return res.status(401).json({ message: 'Invalid token' })
			}
		})

		app.get('/fetchRouletteData', async (req, res) => {
			try {
				const sortedBets = bets.sort((a, b) => b.amount - a.amount)
				const redBets = sortedBets.filter(bet => bet.color === 'red')
				const greenBets = sortedBets.filter(bet => bet.color === 'green')
				const blackBets = sortedBets.filter(bet => bet.color === 'black')
				// Assuming lastNumbers and timeRemaining are defined somewhere in your code
				const response = {
					currentNumber,
					redBets,
					greenBets,
					blackBets,
					lastNumbers,
					timeToSpin,
				}

				return res.json(response)
			} catch (error) {
				return res.status(500).json({ message: 'Error fetching data', error: error.message })
			}
		})

		function sleep(ms) {
			return new Promise(resolve => setTimeout(resolve, ms))
		}

		const getColor = num => {
			if (num === 0) return 'green'
			const number = parseInt(num, 10)
			if (number % 2 === 0) return 'black'
			return 'red'
		}

		setInterval(async () => {
			if (processing) {
				return
			}

			if (timeToSpin > 0) {
				timeToSpin -= 1000
				broadcast({ timeRemaining: timeToSpin, spinning: spinning, processing: processing })
			} else {
				if (!spinning) {
					currentNumber = Math.floor(Math.random() * 36)
					lastNumbers.unshift(currentNumber)

					if (lastNumbers.length > 10) {
						lastNumbers.pop()
					}

					spinning = true
					broadcast({ number: currentNumber, spinning: spinning })

					// Simulate spinning time
					await sleep(SPINNING_TIME)

					spinning = false

					processing = true
					broadcast({ spinning: spinning, processing: processing })
					await processBets(getColor(currentNumber))

					bets = []

					await sleep(1000)

					processing = false

					timeToSpin = SPIN_INTERVAL
					broadcast({
						timeRemaining: timeToSpin,
						lastNumbers: lastNumbers,
						processing: processing,
						bets: bets,
					})
				}
			}
		}, 1000)

		const { ObjectId } = require('mongodb') // Ensure you have this import

		async function processBets(winningColor) {
			let winningBets = []

			for (const bet of bets) {
				const user = await usersCollection.findOne({ _id: new ObjectId(bet.userId) })

				if (bet.color === winningColor) {
					const payoutMultiplier = bet.color === 'green' ? 14 : 2
					const payout = bet.amount * payoutMultiplier
					const newBalance = await changeBalance(usersCollection,user._id,payout)

					// Prepare the winning bet object to broadcast
					winningBets.push({ userId: user._id, balance: newBalance })

					sendMessageToUsers([user._id.toString()], {
						type: 'updateBalance',
						newBalance: newBalance,
					})
				}
			}
		}

		// Function to fetch skins from MongoDB with pagination, filtering, and sorting
		async function fetchSkinsFromDB(collection, query, skip, limit, sortOrder) {
			try {
				// Fetch skins from MongoDB with pagination, filtering, and sorting
				const skins = await collection.find(query).skip(skip).limit(limit).sort({ price: sortOrder }).toArray()
				return skins
			} catch (error) {
				throw new Error('Error fetching skins from db: ' + error.message)
			}
		}

		// Endpoint to fetch skins with pagination, filtering, sorting, and search
		app.get('/fetchSkins', async (req, res) => {
			try {
				const page = parseInt(req.query.page) || 1
				const limit = parseInt(req.query.limit) || 10
				const category = req.query.category || null
				const rarity = req.query.rarity || null
				const sortOrder = req.query.sortOrder || 1
				const searchTerm = req.query.searchTerm || null

				const collection = db.collection('skins')
				const skip = (page - 1) * limit
				const query = {}

				if (category && category !== 'All Weapons') {
					query.category = category
				}
				if (rarity) {
					query.rarity = rarity
				}
				if (searchTerm) {
					query.name = { $regex: searchTerm, $options: 'i' } // Case-insensitive search
				}
				const skins = await fetchSkinsFromDB(collection, query, skip, limit, sortOrder)
				res.json(skins)
			} catch (err) {
				console.error('Error fetching skins:', err)
				res.status(500).json({ error: 'Internal Server Error' })
			}
		})
		app.post('/uploadCase', showcase.admin, async (req, res) => {
            const artwork=showcase.background(req.body.artwork)
            if(req.body.artwork&&!artwork)return res.sendStatus(400)
			const { name, type, image, skins } = req.body

			try {
				// Calculate total chance and case price
				let totalChance = 0
				let casePrice = 0

				skins.forEach(skin => {
					if (skin.chance < 0 || skin.chance > 100) {
						throw new Error(
							`Invalid chance (${skin.chance}) for skin "${skin.name}". Chance must be between 0 and 100.`
						)
					}
					totalChance += skin.chance
					casePrice += skin.price * (skin.chance / 100) * 1.15
				})

				// Check if total chance is exactly 100
				if (totalChance !== 100) {
					throw new Error(`Total chance (${totalChance}) must equal 100.`)
				}

				const newCase = {
                    ...(artwork?{artwork}:{}),
					name,
					type,
					image,
					skins,
					casePrice,
					createdAt: new Date(),
				}

				const result = await casesCollection.insertOne(newCase)
				res.status(201).json({ success: true, message: 'Case uploaded successfully', caseId: result.insertedId })
			} catch (error) {
				res.status(400).json({ success: false, message: 'Error uploading case', error: error.message })
			}
		})

		const RAINBOW_BOOST_MULTIPLIER = 1.3
		const CHANCE_REDUCTION_THRESHOLD = 1050.0

		const applyRainbowBoost = (skins, activeEvents) => {
			const isRainbowActive = activeEvents.some(event => event.name === 'rainbow')

			if (!isRainbowActive) {
				return skins
			}

			// 1. Create a working copy of the skins (maintains user profitability goal)
			const newSkins = skins.map(skin => ({ ...skin }))

			// 2. Separate skins based on the working copy
			const cheapSkins = newSkins.filter(skin => skin.estimatedPriceSkin < CHANCE_REDUCTION_THRESHOLD)
			const valuableSkins = newSkins.filter(skin => skin.estimatedPriceSkin >= CHANCE_REDUCTION_THRESHOLD)

			// 3. CRITICAL EARLY EXIT CHECK:
			if (cheapSkins.length === 0 || valuableSkins.length === 0) {
				return newSkins
			}

			// 5. Calculations for transfer
			const totalCheapChance = cheapSkins.reduce((sum, skin) => sum + skin.chance, 0)
			const totalValuableChance = valuableSkins.reduce((sum, skin) => sum + skin.chance, 0)

			// The total probability mass to be transferred from cheap skins.
			// (This is what makes the event user-profitable/site-unprofitable)
			const probabilityMassToTransfer = totalCheapChance * (RAINBOW_BOOST_MULTIPLIER - 1)

			// 6. Apply the reduction to cheap skins
			let totalReductionApplied = 0

			for (const skin of newSkins) {
				if (skin.estimatedPriceSkin < CHANCE_REDUCTION_THRESHOLD) {
					const reductionRatio = skin.chance / totalCheapChance
					const reduction = probabilityMassToTransfer * reductionRatio

					const newChance = Math.max(0.0001, skin.chance - reduction)

					totalReductionApplied += skin.chance - newChance
					skin.chance = newChance // Precision kept here!
				}
			}

			// 7. Apply the boost to valuable skins (receiving the transferred mass)
			for (const skin of newSkins) {
				if (skin.estimatedPriceSkin >= CHANCE_REDUCTION_THRESHOLD) {
					const boostRatio = skin.chance / totalValuableChance
					const boost = totalReductionApplied * boostRatio
					skin.chance += boost // Precision kept here!
				}
			}

			// 8. ❌ REMOVED: No internal rounding. Precision is maintained for roll logic.

			return newSkins // Return the high-precision adjusted skins
		}

		app.get('/cases', async (req, res) => {
			try {
				const cases = await casesCollection.find({}).toArray()
				res.status(200).json(cases)
			} catch (error) {
				res.status(500).json({ success: false, message: 'Error fetching cases', error: error.message })
			}
		})

		// Route to get a specific case's details
		app.get('/cases/:caseId', async (req, res) => {
			const { caseId } = req.params

			try {
				// 1. Fetch the original case data
				const caseDetail = await casesCollection.findOne({ _id: new ObjectId(caseId) })

				if (!caseDetail) {
					return res.status(404).json({ success: false, message: 'Case not found' })
				}

				// 2. 🆕 Apply the Rainbow Boost to the skins array
				// NOTE: We create a copy of the caseDetail before modification.
				const design = await db.collection('catalogueSettings').findOne({_id:'home'},{projection:{['art.'+caseId]:1}})
                const responseCaseDetail = { ...caseDetail, artwork:design?.art?.[caseId] || caseDetail.artwork }

				// Assuming 'activeEvents' is globally accessible on your server
				// and 'applyRainbowBoost' is the helper function you refined earlier.
				responseCaseDetail.skins = applyRainbowBoost(caseDetail.skins, activeEvents)

				// 🆕 Add the rounding loop for DISPLAY ONLY (Step 8 from previous response)
				for (const skin of responseCaseDetail.skins) {
					// Round to 4 decimal places for display, keep as a number type
					skin.chance = parseFloat(skin.chance.toFixed(4))
				}

				// 3. Send the updated details back
				res.status(200).json(responseCaseDetail)
			} catch (error) {
				// Log the error for debugging
				console.error('Error fetching case detail:', error)
				res.status(500).json({ success: false, message: 'Error fetching case detail', error: error.message })
			}
		})
        const wins = db.collection('recentWins')
        const publishWins = async entries => {
          try {
            const rows = entries.map(({item,caseId,cost}) => ({
              _id:new ObjectId(), caseId, name:item.name, image:item.image, rarity:item.rarity,
              price:item.price, multiple:cost>0 ? item.price/cost : 0
            }))
            if (!rows.length) return
            await wins.insertMany(rows)
            broadcast({action:'recentWins', rows:rows.reverse().slice(0,100)})
            const cutoff = await wins.find().sort({_id:-1}).skip(1999).limit(1).next()
            if (cutoff) await wins.deleteMany({_id:{$lt:cutoff._id}})
          } catch (error) { console.error('Win feed',error.message) }
        }
        app.get('/recent-wins',async(req,res)=>{
          try {
            const rows = await Promise.all([0,2,10].map(multiple=>
              wins.find({multiple:{$gte:multiple}}).sort({_id:-1}).limit(24).toArray()))
            res.json(rows)
          } catch {res.sendStatus(503)}
        })
		// Route to open a case
		app.post('/cases/:caseId/open', ownerOnly, async (req, res) => {
			const { caseId } = req.params
			const { userId, numCases } = req.body
			const inventoryCollection = db.collection('inventory')
			const usersCollection = db.collection('users')
			const transactionsCollection = db.collection('Transakcje')

			try {
				// Find the case data
				const caseData = await casesCollection.findOne({ _id: new ObjectId(caseId) })
				if (!caseData) {
					return res.status(404).json({ success: false, message: 'Case not found' })
				}

				// Extract case price
				const casePrice = caseData.casePrice
				if (!Number.isSafeInteger(numCases) || numCases < 1 || numCases > 100 || !(casePrice >= 0)) return res.sendStatus(400)
                const totalCost = Math.round(casePrice * numCases * 100) / 100

				// Find the user and check if they have enough balance
				const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
				if (!user) {
					return res.status(404).json({ success: false, message: 'User not found' })
				}
				if (user.balance < totalCost) {
					return res.status(404).json({ success: false, message: 'Insufficient balance' })
				}

				// Deduct the cost from the user's balance
				const newBalance = await changeBalance(usersCollection,userId,-totalCost)
                if (newBalance == null) return res.status(400).json({message:'Insufficient balance'})

				// Add EXP and check for level up
				const updatedUser = await addExp(userId, totalCost)

				// Process skins
				let skins = caseData.skins
				const wonSkins = []

				skins = applyRainbowBoost(skins, activeEvents)

				for (let i = 0; i < numCases; i++) {
					// Calculate total chances
					const totalChances = skins.reduce((sum, skin) => sum + skin.chance, 0)
					const randomChance = Math.random() * totalChances
					let cumulativeChance = 0
					let selectedSkin = null

					// Select a skin based on the chance
					for (const skin of skins) {
						cumulativeChance += skin.chance
						if (randomChance <= cumulativeChance) {
							selectedSkin = { ...skin } // Create a shallow copy to modify
							break
						}
					}

					if (!selectedSkin) {
						return res.status(500).json({ success: false, message: 'Error selecting skin' })
					}

					// Remove _id field and add a new unique identifier
					const { _id, chance, estimatedPriceSkin, ...cleanSkin } = selectedSkin
					cleanSkin._id = new ObjectId() // Generate a new unique identifier
					cleanSkin.userId = new ObjectId(userId) // Add userId reference

					// Add the selected skin to the inventory collection
					const inventoryInsertResult = await inventoryCollection.insertOne(cleanSkin)

					if (!inventoryInsertResult.insertedId) {
						return res.status(500).json({ success: false, message: 'Error updating user inventory' })
					}

					wonSkins.push(cleanSkin)
				}

				// Add transaction record
				const transaction = {
					userId: new ObjectId(userId),
					amount: -totalCost,
					balance: newBalance,
					action: numCases > 1 ? 'Otworzono wiele skrzynek' : 'Otworzono skrzynke',
					destination: '/case/' + caseId,
					timestamp: new Date(),
				}
				await transactionsCollection.insertOne(transaction)
                await publishWins(wonSkins.map(item=>({item,caseId,cost:casePrice})))
				res.status(200).json({
					success: true,
					skins: wonSkins,
					newBalance: newBalance,
					level: updatedUser.level,
					exp: updatedUser.exp,
				})
			} catch (error) {
				res.status(500).json({ success: false, message: 'Error opening case', error: error.message })
			}
		})
		app.post('/user/:userId/sell', ownerOnly, async (req, res) => {
			const { userId } = req.params
			const { skinId } = req.body // ID of the skin to sell
			const usersCollection = db.collection('users')
			const inventoryCollection = db.collection('inventory')
			const inventoryHistoryCollection = db.collection('inventoryHistory')
			const transactionsCollection = db.collection('Transakcje')

			try {
				// Find the user
				const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
				if (!user) {
					return res.status(404).json({ message: 'User not found' })
				}

				// Find the skin in the inventory collection
				const skin = await inventoryCollection.findOneAndDelete({ _id: new ObjectId(skinId), userId: new ObjectId(userId) })
				if (!skin) {
					return res.status(404).json({ message: 'Skin already sold or not found in inventory' })
				}

				// Calculate new balance
				const newBalance = await changeBalance(usersCollection,userId,Number(skin.price))

				// Check the number of entries in inventoryHistory for the user
				const historyCount = await inventoryHistoryCollection.countDocuments({ userId: new ObjectId(userId) })

				// Remove oldest entries if the count exceeds 500
				if (historyCount >= 500) {
					const excessCount = historyCount - 499 // Calculate how many entries need to be removed
					await inventoryHistoryCollection.deleteMany(
						{ userId: new ObjectId(userId) },
						{ sort: { soldAt: 1 }, limit: excessCount }
					)
				}

				// Add skin to inventory history with status 'sprzedano'
				const historyEntry = { ...skin, userId: new ObjectId(userId), status: 'sprzedano', soldAt: new Date() }
				await inventoryHistoryCollection.insertOne(historyEntry)

				// Add transaction record
				const transaction = {
					userId: new ObjectId(userId),
					amount: skin.price,
					balance: newBalance,
					action: 'Sprzedano skina',
					timestamp: new Date(),
				}
				await transactionsCollection.insertOne(transaction)

				res.status(200).json({ message: 'Skin sold', newBalance: newBalance })
			} catch (error) {
				res.status(500).json({ message: 'Error selling skin', error: error.message })
			}
		})

		app.post('/user/:userId/sellAll', ownerOnly, async (req, res) => {
			const { userId } = req.params
			const { skins } = req.body // Array of skin IDs to sell
			const usersCollection = db.collection('users')
			const inventoryCollection = db.collection('inventory')
			const inventoryHistoryCollection = db.collection('inventoryHistory')
			const transactionsCollection = db.collection('Transakcje')

			try {
				// Find the user
				const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
				if (!user) {
					return res.status(404).json({ message: 'User not found' })
				}

				// Convert skin IDs to ObjectId
				const skinIdsToSell = skins.map(id => new ObjectId(id))

				// Find all the skins in the inventory collection
				const skinsToSell = []
                for (const _id of skinIdsToSell) {
                    const skin = await inventoryCollection.findOneAndDelete({_id,userId:user._id})
                    if (skin) skinsToSell.push(skin)
                }
                if (!skinsToSell.length) return res.sendStatus(404)
                const totalSellPrice = skinsToSell.reduce((sum,skin)=>sum+Number(skin.price),0)
                const newBalance = await changeBalance(usersCollection,userId,totalSellPrice)

                // Check the number of entries in inventoryHistory for the user
				const historyCount = await inventoryHistoryCollection.countDocuments({ userId: new ObjectId(userId) })

				// Remove oldest entries if the count will exceed 500
				const entriesToAdd = skinsToSell.length
				if (historyCount + entriesToAdd > 500) {
					const excessCount = historyCount + entriesToAdd - 500
					const excessEntries = await inventoryHistoryCollection
						.find({ userId: new ObjectId(userId) })
						.sort({ soldAt: 1 })
						.limit(excessCount)
						.toArray()
					const excessEntryIds = excessEntries.map(entry => entry._id)
					await inventoryHistoryCollection.deleteMany({ _id: { $in: excessEntryIds } })
				}

				// Add skins to inventory history with status 'sprzedano'
				const historyEntries = skinsToSell.map(skin => ({
					...skin,
					userId: new ObjectId(userId),
					status: 'sprzedano',
					soldAt: new Date(),
				}))
				await inventoryHistoryCollection.insertMany(historyEntries)

				// Add transaction record
				const transaction = {
					userId: new ObjectId(userId),
					amount: totalSellPrice,
					balance: newBalance,
					action: 'Sprzedano wiele skinów',
					timestamp: new Date(),
				}
				await transactionsCollection.insertOne(transaction)

				res.status(200).json({ message: 'All selected skins sold', newBalance: newBalance })
			} catch (error) {
				res.status(500).json({ message: 'Error selling skins', error: error.message })
			}
		})

		// User details route
		app.get('/profile/:id', async (req, res) => {
			const userId = req.params.id
			try {
				const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
				if (!user) {
					return res.status(404).json({ message: 'User not found' })
				}
				const inventory = await (await inventoryCollection.find({ userId: new ObjectId(userId) }).toArray()).reverse()
				res.json({
					id: user._id,
					username: user.username,
					balance: user.balance,
					role: user.role,
					exp: user.exp,
					level: user.level,
					inventory: inventory,
					profileImage: user.profileImage,
				})
			} catch (error) {
				res.status(500).json({ message: 'Error fetching user details', error: error.message })
			}
		})
		const baseExp = 100
		const getExpForNextLevel = level => {
			return baseExp * Math.pow(level, 2)
		}

		const addExp = async (userId, amountSpent) => {
			const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
			if (!user) throw new Error('User not found')

			user.exp = parseFloat(user.exp)
			user.level = parseFloat(user.level)
			user.exp += amountSpent // 1 dollar spent = 1 EXP
			let expForNextLevel = getExpForNextLevel(user.level)

			while (user.exp >= expForNextLevel) {
				user.exp -= expForNextLevel
				user.level += 1
				expForNextLevel = getExpForNextLevel(user.level)
			}

			await usersCollection.updateOne({ _id: new ObjectId(userId) }, { $set: { exp: user.exp, level: user.level } })

			return user
		}

		app.get('/user/:userId/inventoryHistory', ownerOnly, async (req, res) => {
			const { userId } = req.params
			const inventoryHistoryCollection = db.collection('inventoryHistory')

			try {
				// Fetch inventory history for the user
				const inventoryHistory = await (
					await inventoryHistoryCollection.find({ userId: new ObjectId(userId) }).toArray()
				).reverse()
				res.status(200).json(inventoryHistory)
			} catch (error) {
				res.status(500).json({ message: 'Error fetching inventory history', error: error.message })
			}
		})
		app.put('/profile/:id/updateProfileImage', ownerOnly, async (req, res) => {
			const userId = req.params.id
			const { profileImage } = req.body

			if (!profileImage) {
				return res.status(400).json({ message: 'No profile image URL provided' })
			}

			try {
				const result = await usersCollection.findOneAndUpdate(
					{ _id: new ObjectId(userId) },
					{ $set: { profileImage: profileImage } },
					{ returnDocument: 'after' }
				)

				if (!result) {
					return res.status(404).json({ message: 'User not found' })
				}

				res.json(result)
			} catch (error) {
				res.status(500).json({ message: 'Error updating profile image', error: error.message })
			}
		})
		app.put('/profile/:id/updateUsername', ownerOnly, async (req, res) => {
			const userId = req.params.id
			const { username } = req.body

			if (!username) {
				return res.status(400).json({ message: 'No username provided' })
			}

			try {
				const result = await usersCollection.findOneAndUpdate(
					{ _id: new ObjectId(userId) },
					{ $set: { username: username } },
					{ returnDocument: 'after' }
				)

				if (!result) {
					return res.status(404).json({ message: 'User not found' })
				}

				res.json(result)
			} catch (error) {
				res.status(500).json({ message: 'Error updating username', error: error.message })
			}
		})
		// Route to get paginated transactions for a user
		app.get('/user/:userId/transactions', ownerOnly, async (req, res) => {
			const { userId } = req.params
			const { page = 1, limit = 30 } = req.query // Default to page 1 and 30 items per page
			const transactionsCollection = db.collection('Transakcje')

			const pageNumber = parseInt(page)
			const limitNumber = parseInt(limit)
			const skip = (pageNumber - 1) * limitNumber

			try {
				// Find the transactions for the user with pagination
				const transactions = await transactionsCollection
					.find({ userId: new ObjectId(userId) })
					.sort({ timestamp: -1 }) // Sort by most recent
					.skip(skip)
					.limit(limitNumber)
					.toArray()

				const totalTransactions = await transactionsCollection.countDocuments({ userId: new ObjectId(userId) })
				const totalPages = Math.ceil(totalTransactions / limitNumber)

				res.status(200).json({ transactions, totalPages })
			} catch (error) {
				res.status(500).json({ message: 'Error fetching transactions', error: error.message })
			}
		})

		// Function to fetch cases from MongoDB with pagination, filtering, and sorting
		async function fetchCasesFromDB(collection, query, skip, limit) {
			try {
				const cases = await collection.find(query).skip(skip).limit(limit).toArray()
				return cases
			} catch (error) {
				throw new Error('Error fetching cases from db: ' + error.message)
			}
		}

		// Endpoint to fetch cases with pagination, filtering, sorting, and search
		app.get('/fetchCases', async (req, res) => {
			try {
				const page = parseInt(req.query.page) || 1
				const limit = parseInt(req.query.limit) || 10
				const searchTerm = req.query.searchTerm || null
				const category = req.query.category || null
				const lowerBudget = parseFloat(req.query.lowerBudget) || 0
				const upperBudget = parseFloat(req.query.upperBudget) || 50

				const collection = db.collection('cases')
				const skip = (page - 1) * limit
				const query = {}

				if (searchTerm) {
					query.name = { $regex: searchTerm, $options: 'i' } // Case-insensitive search
				}
				if (category) {
					query.type = category
				}
				query.casePrice = { $gte: lowerBudget, $lte: upperBudget }

				const cases = await fetchCasesFromDB(collection, query, skip, limit)
				res.json(cases)
			} catch (err) {
				console.error('Error fetching cases:', err)
				res.status(500).json({ error: 'Internal Server Error' })
			}
		})

		const sanitizeUser = user => ({
			_id: user._id,
			username: user.username,
			role: user.role,
			exp: user.exp,
			level: user.level,
			profileImage: user.profileImage,
			bot: user.bot ? true : false,
		})

        await require('./battles')({app, db, broadcast, notify:sendMessageToUsers,
          boost: skins=>applyRainbowBoost(skins,activeEvents), publishWins})

		// ADMIN ROUTES

		// Global message broadcast
		app.post('/admin/globalMessage', async (req, res) => {
			const { message, id } = req.body
			if (!message && id) return res.status(400).json({ success: false, message: 'Message and id required' })

			try {
				const user = await usersCollection.findOne({ _id: new ObjectId(id) })
				if (!user) {
					return res.status(404).json({ message: 'User not found' })
				}
				broadcast({ action: 'globalMessage', message: message, user: sanitizeUser(user) })
				res.status(200).json({ success: true, message: 'Global message broadcasted.' })
			} catch (error) {
				console.error('Error broadcasting global message:', error)
				res.status(500).json({ success: false, message: 'Error sending global message.' })
			}
		})

		// Helper: broadcast active events list
		const broadcastActiveEvents = () => {
			broadcast({ action: 'activeEventsUpdate', events: activeEvents })
		}

		// --- GLOBAL EVENT START ---
		app.post('/admin/triggerEvent', async (req, res) => {
			const { event, duration } = req.body
			if (!event) return res.status(400).json({ success: false, message: 'Event type required' })

			const eventId = Date.now().toString()
			const eventObj = { id: eventId, name: event, duration, remaining: duration }
			activeEvents.push(eventObj)
			console.log(eventObj)
			// Send the properties directly, not nested in eventObj
			broadcast({
				action: 'startEvent',
				id: eventObj.id,
				event: eventObj.name, // Client expects 'event' for the name
				duration: eventObj.duration,
			}) // broadcast to clients with full active list

			broadcastActiveEvents()

			// countdown tick
			const timer = setInterval(() => {
				const e = activeEvents.find(ev => ev.id === eventId)
				if (!e) return clearInterval(timer)

				e.remaining--
				if (e.remaining <= 0) {
					// auto stop
					activeEvents = activeEvents.filter(ev => ev.id !== eventId)
					broadcast({ action: 'stopEvent', event })
					broadcastActiveEvents()
					clearInterval(timer)
				} else {
					broadcastActiveEvents()
				}
			}, 1000)
			res.status(200).json({ success: true, message: `Event "${event}" started for ${duration}s`, id: eventId })
		})

		// --- MANUAL STOP EVENT ---
		app.post('/admin/stopEvent', async (req, res) => {
			const { id } = req.body
			if (!id) return res.status(400).json({ success: false, message: 'Event ID required' })

			const found = activeEvents.find(ev => ev.id === id)
			if (!found) return res.status(404).json({ success: false, message: 'Event not found' })

			activeEvents = activeEvents.filter(ev => ev.id !== id)
			broadcast({ action: 'stopEvent', event: found.name })
			broadcastActiveEvents()

			res.status(200).json({ success: true, message: `Event "${found.name}" stopped.` })
		})

		// --- SPAWN EVENT CASE ---
		app.post('/admin/spawnCase', async (req, res) => {
			const { caseId, duration = 300 } = req.body // Get duration, default to 300s
			if (!caseId) return res.status(400).json({ success: false, message: 'Case ID required' })

			try {
				const caseData = await casesCollection.findOne({ _id: new ObjectId(caseId) })
				if (!caseData) return res.status(404).json({ success: false, message: 'Case not found' })

				const eventId = Date.now().toString()
				const eventName = `Case: ${caseData.name}`
				const eventObj = { id: eventId, name: eventName, duration, remaining: duration }

				activeEvents.push(eventObj)
				broadcast({ action: 'spawnEventCase', case: caseData, duration }) // Let client know
				broadcastActiveEvents() // Update list // --- ADDED TIMER LOGIC ---

				const timer = setInterval(() => {
					const e = activeEvents.find(ev => ev.id === eventId)
					if (!e) return clearInterval(timer) // Stopped manually
					e.remaining--
					if (e.remaining <= 0) {
						// Auto stop
						activeEvents = activeEvents.filter(ev => ev.id !== eventId)
						broadcast({ action: 'stopEvent', event: eventName })
						broadcastActiveEvents()
						clearInterval(timer)
					} else {
						broadcastActiveEvents() // Update list every second
					}
				}, 1000) // --- END TIMER LOGIC ---
				res.status(200).json({ success: true, message: `Event case spawned for ${duration}s.` })
			} catch (error) {
				console.error('Error spawning event case:', error)
				res.status(500).json({ success: false, message: 'Error spawning event case.' })
			}
		})
        server.listen(Number(PORT),process.env.BIND_HOST || '127.0.0.1',()=>console.log('HazardLiska ready on', PORT))
    } catch (error) {
        console.error('Node startup failed:', error.message)
        process.exit(1)
	}
}

connectToMongoDB()
