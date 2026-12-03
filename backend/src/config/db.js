import mongoose from 'mongoose'
import { logger } from '../utils/logger.js'

const connection = mongoose.connection

connection.on('disconnected', () => {
  logger.warn('MongoDB connection lost; the driver will attempt to reconnect')
})

connection.on('reconnected', () => {
  logger.info('MongoDB connection restored')
})

connection.on('error', (error) => {
  // Do not log driver messages here: some include network details.
  logger.warn('MongoDB connection error', { errorType: error.name ?? 'MongoError' })
})

export async function connectDB() {
  try {
    const connection = process.env.MONGODB_URI
    if (!connection) {
      throw new Error('MONGODB_URI is required. Add it to backend/.env.')
    }

    await mongoose.connect(connection, { serverSelectionTimeoutMS: 10000 })
    console.log('Connected to MongoDB')
    return mongoose.connection
  } catch (error) {
    const message = error.message?.toLowerCase() ?? ''
    if (error.code === 18 || message.includes('authentication failed') || message.includes('bad auth')) {
      const safeMessage = 'MongoDB authentication failed. Check the MongoDB Database Access credentials and URL-encode reserved characters.'
      logger.error(`Error connecting to MongoDB: ${safeMessage} URI and credentials were not logged.`)
      throw new Error(safeMessage)
    }

    const safeMessage = 'MongoDB connection failed. Check the URI, cluster availability, and Atlas IP access list. URI and credentials were not logged.'
    logger.error(`Error connecting to MongoDB: ${safeMessage}`)
    throw new Error(safeMessage)
  }
}
