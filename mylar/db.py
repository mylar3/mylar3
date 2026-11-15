#  This file is part of Mylar.
#
#  Mylar is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mylar is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mylar.  If not, see <http://www.gnu.org/licenses/>.

#####################################
## Stolen from Sick-Beard's db.py  ##
#####################################



import functools
import os
import sqlite3
import threading
import time
import re

import mylar
from . import logger

# Serialises writes only - with WAL enabled, reads can run alongside a writer.
# Re-entrant so upsert can hold it across its UPDATE and INSERT.
db_lock = threading.RLock()

# One connection per thread per database file, reused across DBConnection() calls.
_local = threading.local()

def dbFilename(filename="mylar.db"):

    return os.path.join(mylar.DATA_DIR, filename)

@functools.lru_cache(maxsize=256)
def _compile_regexp(exp):
    return re.compile(exp)

def _sqlite_regexp(exp, item):
    if exp is None or item is None:
        return False
    return _compile_regexp(exp).search(item) is not None

def _thread_connection(path):
    connections = getattr(_local, 'connections', None)
    if connections is None:
        connections = _local.connections = {}
    connection = connections.get(path)
    if connection is None:
        connection = sqlite3.connect(path, timeout=20)
        connection.row_factory = sqlite3.Row
        # Support REGEXP in SQLITE queries
        connection.create_function("REGEXP", 2, _sqlite_regexp, deterministic= True)
        connections[path] = connection
    return connection

def close_thread_connections():
    """Close any connections the calling thread has open (eg. before deleting/replacing the db file)."""
    connections = getattr(_local, 'connections', None) or {}
    for connection in connections.values():
        try:
            connection.close()
        except sqlite3.Error:
            pass
    connections.clear()

class DBConnection:

    def __init__(self, filename="mylar.db"):

        self.filename = filename
        self.connection = _thread_connection(dbFilename(filename))

    def fetch(self, query, args=None):

        if query == None:
            return

        sqlResult = None
        attempt = 0

        while attempt < 5:
            try:
                if args == None:
                    #logger.fdebug("[FETCH] : " + query)
                    cursor = self.connection.cursor()
                    sqlResult = cursor.execute(query)
                else:
                    #logger.fdebug("[FETCH] : " + query + " with args " + str(args))
                    cursor = self.connection.cursor()
                    sqlResult = cursor.execute(query, args)
                # get out of the connection attempt loop since we were successful
                break
            except sqlite3.OperationalError as e:
                if any(['unable to open database file' in e.args[0], 'database is locked' in e.args[0]]):
                    logger.warn('Database Error: %s' % e)
                    attempt += 1
                    time.sleep(1)
                else:
                    logger.warn('DB error: %s' % e)
                    raise
            except sqlite3.DatabaseError as e:
                logger.error('Fatal error executing query: %s' % e)
                raise

        return sqlResult

    def action(self, query, args=None, executemany=False):

        with db_lock:
            if query == None:
                return

            sqlResult = None
            attempt = 0

            while attempt < 5:
                try:
                    if args == None:
                        if executemany is False:
                            sqlResult = self.connection.execute(query)
                        else:
                            sqlResult = self.connection.executemany(query)
                    else:
                        if executemany is False:
                            sqlResult = self.connection.execute(query, args)
                        else:
                            sqlResult = self.connection.executemany(query, args)
                    self.connection.commit()
                    return sqlResult
                except sqlite3.OperationalError as e:
                    if any(['unable to open database file' in e.args[0], 'database is locked' in e.args[0]]):
                        logger.warn('Database Error: %s' % e)
                        logger.warn('sqlresult: %s' %  query)
                        attempt += 1
                        if attempt >= 5:
                            logger.error('Database action failed after %s attempts: %s :: %s' % (attempt, query, e))
                            return None
                    else:
                        logger.error('Database error executing %s :: %s' % (query, e))
                        raise
                finally:
                    # never leave a failed statement's transaction open - this thread's connection is reused,
                    # and an open write transaction keeps the database locked for every other connection
                    if self.connection.in_transaction:
                        self.connection.rollback()

                time.sleep(1)

            return None

    def select(self, query, args=None):

        sqlResults = self.fetch(query, args).fetchall()

        if sqlResults == None:
            return []

        return sqlResults

    def selectone(self, query, args=None):
        sqlResults = self.fetch(query, args)

        if sqlResults == None:
            return []

        return sqlResults


    def upsert(self, tableName, valueDict, keyDict):

        genParams = lambda myDict: [x + " = ?" for x in list(myDict.keys())]

        # hold the write lock across both statements so two threads can't both miss the UPDATE and INSERT duplicates
        with db_lock:
            changesBefore = self.connection.total_changes

            query = "UPDATE " + tableName + " SET " + ", ".join(genParams(valueDict)) + " WHERE " + " AND ".join(genParams(keyDict))

            if self.action(query, list(valueDict.values()) + list(keyDict.values())) is None:
                # the UPDATE never ran (database stayed locked) - an INSERT now could create a duplicate row
                return

            if self.connection.total_changes == changesBefore:
                query = "INSERT INTO " +tableName +" (" + ", ".join(list(valueDict.keys()) + list(keyDict.keys())) + ")" + \
                            " VALUES (" + ", ".join(["?"] * len(list(valueDict.keys()) + list(keyDict.keys()))) + ")"
                self.action(query, list(valueDict.values()) + list(keyDict.values()))
