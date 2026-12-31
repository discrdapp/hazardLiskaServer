const jwt = require('jsonwebtoken')
const bcrypt = require('bcrypt')
const { ObjectId } = require('mongodb')

function publicProfile(user) {
  const {username, balance, role, exp, level, profileImage} = user
  return {id: user._id, username, balance, role, exp, level, profileImage}
}

module.exports = function accounts(app, usersCollection) {
  app.post('/blackjack/identity', async (req, res) => {
    res.set('Cache-Control', 'no-store')
    const token = /^Bearer ([^ ]+)$/.exec(req.get('Authorization') || '')?.[1]
    if (!token || !process.env.JWT_SECRET) return res.sendStatus(401)
    let claims
    try {
      claims = jwt.verify(token, process.env.JWT_SECRET, {algorithms: ['HS256']})
      if (!Number.isSafeInteger(claims.exp) || !/^[a-f0-9]{24}$/.test(claims.id)) return res.sendStatus(401)
    } catch {
      return res.sendStatus(401)
    }
    try {
      const user = await usersCollection.findOne({_id: new ObjectId(claims.id)}, {projection:{username:1,role:1}})
      if (!user) return res.sendStatus(401)
      res.json({id:String(user._id), name:user.username, dealer:user.role==="admin", expires:claims.exp})
    } catch {
      res.sendStatus(503)
    }
  })

		// Register route
		app.post('/register', async (req, res) => {
			const { username, email, password, profileImage = '/defaultpfp.png' } = req.body
			try {
				const normalizedEmail = email.toLowerCase()
				const userExists = await usersCollection.findOne({ email: normalizedEmail })
				if (userExists) {
					return res.status(400).json({ message: 'Email already in use' })
				}
				const hashedPassword = await bcrypt.hash(password, 10)
				const newUser = {
					username,
					email: normalizedEmail,
					password: hashedPassword,
					balance: Number(process.env.INITIAL_PLAY_CHIPS || 0),
					role: 'user',
					exp: 0, // Initialize EXP
					level: 1, // Initialize level
					profileImage, // Include profileImage
					createdAt: new Date(),
					inventory: [],
				}
				const result = await usersCollection.insertOne(newUser)
				const token = jwt.sign({ id: result.insertedId, role: newUser.role }, process.env.JWT_SECRET, {
					expiresIn: '7d',
				})
				res.status(201).json({ token, user: publicProfile({ ...newUser, _id: result.insertedId }) })
			} catch (error) {
				res.status(500).json({ message: 'Error registering user', error: error.message })
			}
		})

		// Login route
		app.post('/login', async (req, res) => {
			const { email, password } = req.body
			try {
				const normalizedEmail = email.toLowerCase()
				const user = await usersCollection.findOne({ email: normalizedEmail })
				if (!user) {
					return res.status(400).json({ message: 'User not found' })
				}
				const isMatch = await bcrypt.compare(password, user.password)
				if (!isMatch) {
					return res.status(400).json({ message: 'Invalid password' })
				}
				const token = jwt.sign({ id: user._id, role: user.role }, process.env.JWT_SECRET, { expiresIn: '7d' })
				res.json({
					message: 'Login successful',
					token,
					user: publicProfile(user),
				})
			} catch (error) {
				res.status(500).json({ message: 'Error logging in', error: error.message })
			}
		})

		// User details route
		app.get('/user/:id', async (req, res) => {
			const userId = req.params.id
			try {
				const user = await usersCollection.findOne({ _id: new ObjectId(userId) })
				if (!user) {
					return res.status(404).json({ message: 'User not found' })
				}
				res.json({
					id: user._id,
					username: user.username,
					balance: user.balance,
					role: user.role,
					exp: user.exp,
					level: user.level,
					profileImage: user.profileImage,
				})
			} catch (error) {
				res.status(500).json({ message: 'Error fetching user details', error: error.message })
			}
		})

}
