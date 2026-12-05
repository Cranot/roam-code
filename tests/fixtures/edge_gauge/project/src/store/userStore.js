export default class UserStore {
  constructor() {
    this.rows = new Map();
  }

  get(id) {
    return this.rows.get(id);
  }

  compare(left, right) {
    return left.id - right.id;
  }

  sorted() {
    return [...this.rows.values()].sort((a, b) => this.compare(a, b));
  }
}
