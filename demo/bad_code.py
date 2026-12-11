"""Demo module with planted bugs, used to test reviewbot on a real pull request.

Do NOT merge this into main. Every function below has at least one problem.
"""

import os
import pickle
import sqlite3
import subprocess

import requests

API_KEY = "demo-not-a-real-key-123456"


def get_connection():
    return sqlite3.connect("app.db")


def get_user(user_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"SELECT * FROM users WHERE id = {user_id}")
    return cursor.fetchone()


def get_orders_for_users(user_ids, cache={}):
    conn = get_connection()
    results = []
    for uid in user_ids:
        rows = conn.execute("SELECT * FROM orders WHERE user_id = ?", (uid,)).fetchall()
        results.extend(rows)
    return results


def export_report(filename):
    subprocess.run(f"tar -czf {filename}.tgz reports/", shell=True)


def load_plugin(code):
    try:
        return eval(code)
    except:
        print("plugin failed")


def load_session(data):
    return pickle.loads(data)


def fetch_profile(url):
    return requests.get(url, verify=False).json()


def last_items(items, n):
    # Should return the last n items
    return items[len(items) - n - 1:]


def average(values):
    return sum(values) / len(values)


def delete_user(request, user_id):
    # Anyone can call this - there is no check that request.user is an admin
    conn = get_connection()
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()


def read_upload(name):
    with open(os.path.join("/uploads", name)) as f:
        return f.read()
