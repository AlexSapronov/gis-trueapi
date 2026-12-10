package ru.gistrueapi.warehouse

import androidx.room.*

@Entity(tableName = "scans", indices = [Index(value = ["id"], unique = true)])
data class QueuedScan(
    @PrimaryKey(autoGenerate = true) val sequence: Long = 0,
    val id: String, val device: String, val origin: String, val instance: String,
    val document: String, val operation: String, val raw: String, val createdAt: Long,
    val state: String = "pending", val attempts: Int = 0, val error: String = "",
    val request: String = "", val result: String = ""
)

@Entity(tableName = "tasks")
data class SavedTask(@PrimaryKey val key: String, val origin: String, val instance: String,
                     val document: String, val operation: String, val snapshot: String)

@Dao
interface QueueDao {
    @Insert fun insert(scan: QueuedScan): Long
    @Update fun update(scan: QueuedScan)
    @Query("SELECT * FROM scans ORDER BY sequence") fun all(): List<QueuedScan>
    @Query("SELECT * FROM scans WHERE id=:id") fun find(id: String): QueuedScan?
    @Query("UPDATE scans SET state='pending' WHERE state='sending'") fun recoverSending()
    @Insert(onConflict = OnConflictStrategy.REPLACE) fun saveTask(task: SavedTask)
    @Query("SELECT * FROM tasks") fun tasks(): List<SavedTask>
}

@Database(entities = [QueuedScan::class, SavedTask::class], version = 1, exportSchema = false)
abstract class QueueDatabase : RoomDatabase() { abstract fun queue(): QueueDao }
