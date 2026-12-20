"""ЛР № 3. UC-11 — выпуск бета-главы для оплативших её читателей."""
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Protocol

from django.conf import settings
from django.http import JsonResponse
from django.test import RequestFactory
from django.views.decorators.http import require_POST


@dataclass(frozen=True)
class Target:
    book_id: int
    chapter_id: int
    version_id: int


# Строка выборки по книге — покупатель, бета-доступ, подтверждение оплаты.
Orders = Iterable[tuple[int, int, int]]


def beta_readers(orders: Orders) -> set[int]:
    return {buyer for buyer, beta, paid in orders if beta and paid}


class ReleaseStore(Protocol):
    def purchases(self, target: Target) -> Orders: ...
    def grant(self, version_id: int, readers: set[int]) -> int: ...


@dataclass
class ReleaseService:
    store: ReleaseStore
    select_readers: Callable[[Orders], set[int]] = beta_readers

    def confirm(self, target: Target) -> int:
        orders = self.store.purchases(target)
        readers = self.select_readers(orders)
        return self.store.grant(target.version_id, readers)


def enqueue(db: sqlite3.Connection, grant_id: int) -> None:
    db.execute("INSERT INTO mail_job(grant_id, link) VALUES (?, ?)",
               (grant_id, f"/read/{grant_id}/"))


@dataclass
class SqliteStore:
    db: sqlite3.Connection

    def purchases(self, target: Target) -> Orders:
        version = self.db.execute("""
            SELECT 1 FROM version v JOIN chapter c ON c.id = v.chapter_id
            WHERE c.book_id = ? AND c.id = ? AND v.id = ?
        """, (target.book_id, target.chapter_id, target.version_id)).fetchone()
        if version is None:
            raise LookupError("Версия не найдена")
        return self.db.execute("""
            SELECT p.buyer_id, p.beta, pay.purchase_id IS NOT NULL
            FROM purchase p LEFT JOIN payment pay ON pay.purchase_id = p.id
            WHERE p.book_id = ?
        """, (target.book_id,))

    def grant(self, version_id: int, readers: set[int]) -> int:
        count = 0
        with self.db:
            for buyer_id in readers:
                result = self.db.execute("""
                    INSERT INTO read_grant(buyer_id, version_id) VALUES (?, ?)
                    ON CONFLICT(buyer_id, version_id) DO NOTHING
                """, (buyer_id, version_id))
                if result.rowcount:
                    enqueue(self.db, result.lastrowid)
                    count += 1
        return count


@require_POST
def release(request, service: ReleaseService):
    if not request.user.is_publisher:
        return JsonResponse({"error": "forbidden"}, status=403)
    try:
        target = Target(
            int(request.POST["book_id"]),
            int(request.POST["chapter_id"]),
            int(request.POST["version_id"]),
        )
    except (KeyError, ValueError):
        return JsonResponse({"error": "invalid_target"}, status=400)
    try:
        count = service.confirm(target)
    except LookupError:
        return JsonResponse({"error": "unknown_version"}, status=404)
    return JsonResponse({"new_recipients": count})


def demo():
    settings.configure(DEFAULT_CHARSET="utf-8")
    db = sqlite3.connect(":memory:")
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE book(id INTEGER PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE chapter(id INTEGER PRIMARY KEY, book_id INTEGER NOT NULL REFERENCES book);
        CREATE TABLE version(id INTEGER PRIMARY KEY, chapter_id INTEGER NOT NULL REFERENCES chapter,
                             body TEXT NOT NULL);
        CREATE TABLE buyer(id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE);
        CREATE TABLE purchase(id INTEGER PRIMARY KEY, buyer_id INTEGER NOT NULL REFERENCES buyer,
                              book_id INTEGER NOT NULL REFERENCES book, beta INTEGER NOT NULL CHECK(beta IN (0, 1)));
        CREATE TABLE payment(purchase_id INTEGER PRIMARY KEY REFERENCES purchase);
        CREATE TABLE read_grant(id INTEGER PRIMARY KEY, buyer_id INTEGER NOT NULL REFERENCES buyer,
                                version_id INTEGER NOT NULL REFERENCES version, UNIQUE(buyer_id, version_id));
        CREATE TABLE mail_job(grant_id INTEGER PRIMARY KEY REFERENCES read_grant, link TEXT NOT NULL UNIQUE);

        INSERT INTO book VALUES (1, 'Книга А'), (2, 'Книга Б');
        INSERT INTO chapter VALUES (3, 1);
        INSERT INTO version VALUES (2, 3, 'Текст второй версии главы');
        INSERT INTO buyer VALUES (1, 'irina@example.test'), (2, 'oleg@example.test'),
                                 (3, 'alina@example.test'), (4, 'denis@example.test');
        INSERT INTO purchase VALUES (1, 1, 1, 1), (2, 2, 2, 1), (3, 3, 1, 0), (4, 4, 1, 1);
        INSERT INTO payment VALUES (1), (2), (3);
    """)
    service = ReleaseService(SqliteStore(db))
    client = RequestFactory()
    for book in (1, 1, 2):
        request = client.post("/release/", {"book_id": book, "chapter_id": 3, "version_id": 2})
        request.user = SimpleNamespace(is_publisher=True)  # Издатель уже вошёл в систему.
        response = release(request, service)
        print(response.status_code, response.content.decode())

    for email, link in db.execute("""
        SELECT b.email, m.link FROM mail_job m
        JOIN read_grant g ON g.id = m.grant_id JOIN buyer b ON b.id = g.buyer_id
    """):
        print(email, link)
    db.close()


if __name__ == "__main__":
    demo()
