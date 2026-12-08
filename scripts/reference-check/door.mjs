// The reference's own door: ts-stack's auth and payment middleware, unmodified,
// at the versions of ts-stack 57c5f130. Only the SERVER's wallet is a stub: a
// ProtoWallet (real keys, nonces, signatures) whose internalizeAction accepts a
// transaction the first time it sees its txid, as a storage wallet would.
import express from 'express'
import { ProtoWallet, PrivateKey, Beef } from '@bsv/sdk'
import { createAuthMiddleware } from '@bsv/auth-express-middleware'
import { createPaymentMiddleware } from '@bsv/payment-express-middleware'

const port = Number(process.argv[2] ?? 18602)
const proto = new ProtoWallet(PrivateKey.fromRandom())
const seen = new Set()
const wallet = new Proxy(proto, {
  get (target, prop) {
    if (prop === 'internalizeAction') {
      return async ({ tx }) => {
        const txid = Beef.fromBinary(Array.from(tx)).atomicTxid
        const isNew = !seen.has(txid)
        seen.add(txid)
        return { accepted: true, isMerge: !isNew }
      }
    }
    const value = target[prop]
    return typeof value === 'function' ? value.bind(target) : value
  }
})

const app = express()
app.use(createAuthMiddleware({ wallet, captureRawBody: true }))
app.use(createPaymentMiddleware({ wallet, enableMultipart: true, calculateRequestPrice: () => 100 }))
app.post('/paid', (req, res) => {
  res.json({ ok: true, satoshisPaid: req.payment?.satoshisPaid, txid: req.payment?.txid, echo: req.body })
})
app.listen(port, '127.0.0.1', () => console.log(`door ${port}`))
