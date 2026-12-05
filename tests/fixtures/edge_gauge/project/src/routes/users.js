import UserStore from '../store/userStore.js';
import { LruCache } from '../cache/lruCache.js';
import { compare } from '../util/format.js';

const store = new UserStore();

export function listUsers(req) {
  const ids = req.query.ids || [];
  return ids.map((id) => store.get(id)).sort(compare);
}

export function findUser(id) {
  const cache = new LruCache(10);
  const hit = cache.get(id);
  if (hit) return hit;
  const user = store.get(id);
  cache.set(id, user);
  return user;
}

export function createRouter() {
  return { handle: (req, res) => res.end(JSON.stringify(listUsers(req))) };
}
