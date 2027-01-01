/** The last action, for as long as it can be undone: the server allows 30 s. */
export class Last<T> {
  value = $state<T | null>(null);
  #timer: ReturnType<typeof setTimeout> | undefined;

  set(v: T) {
    this.value = v;
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => (this.value = null), 29000);
  }

  clear() {
    clearTimeout(this.#timer);
    this.value = null;
  }

  /** Hands it over for undoing; there is no second time. */
  take(): T | null {
    const v = this.value as T | null;
    this.clear();
    return v;
  }
}
