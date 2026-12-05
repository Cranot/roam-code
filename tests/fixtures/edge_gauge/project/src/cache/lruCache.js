export class LruCache {
  constructor(limit) {
    this.limit = limit;
    this.map = new Map();
  }

  get(key) {
    const value = this.map.get(key);
    this.log('get ' + key);
    return value;
  }

  set(key, value) {
    this.map.set(key, value);
    this.evict();
  }

  evict() {
    if (this.map.size > this.limit) {
      this.map.delete(this.map.keys().next().value);
    }
  }

  log(message) {
    console.log(message);
  }
}
