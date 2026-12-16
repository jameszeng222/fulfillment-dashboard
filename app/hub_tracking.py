"""Read-only 17TRACK polling policy for the managed hub."""
from . import core, postnet, tracking_freshness as tf, trajectory_rules


def select_batch(db, limit, stats):
    # Materialize before joining rule hits. Keeping both windowed plans live
    # at once can exceed the hub's read connection memory budget.
    db.execute("CREATE OR REPLACE TEMP TABLE hub_poll_scope AS " + tf.scope(db) +
               "SELECT * FROM scope")
    if core.columns(db,postnet.TABLE):
        db.execute(f"""UPDATE hub_poll_scope q SET last_status='Delivered' FROM {postnet.TABLE} p
            WHERE q.order_no=p.履约单号 AND q.number=p.number""")
    follow = trajectory_rules.followup_numbers(db, active_only=True)
    # Allow a five-minute scheduler tick before each target deadline.
    db.execute("""CREATE OR REPLACE TEMP TABLE hub_poll_queue AS
        WITH unique_numbers AS (
          SELECT *, count(DISTINCT nullif(lower(trim(C端承运商)),'')) OVER (PARTITION BY number)>1 AS conflict
          FROM hub_poll_scope
          QUALIFY row_number() OVER(PARTITION BY number ORDER BY shipped_at DESC,order_no)=1
        ), lanes AS (
          SELECT *, CASE
            WHEN last_status='Delivered' THEN 1440
            WHEN shipped_at>now-INTERVAL '1 hour' THEN 15
            WHEN last_status='OutForDelivery' OR number IN (SELECT unnest(?::VARCHAR[])) THEN 30
            WHEN shipped_at<now-INTERVAL '1 day' AND
              (last_status IS NULL OR last_status IN ('Expired','NotFound')
               OR outcome IN ('unmatched','empty','carrier_conflict'))
              THEN IF(shipped_at<now-INTERVAL '14 days',1440,360)
            ELSE 60 END AS minutes
          FROM unique_numbers
        )
        SELECT *, checked_at IS NULL OR checked_at<=now-(minutes-5)*INTERVAL '1 minute' AS ready
        FROM lanes""",[follow])
    result = db.execute("""SELECT count(*) FILTER(WHERE ready) AS waiting,
        count(*) FILTER(WHERE minutes<=60) AS active,
        count(*) FILTER(WHERE minutes<=60 AND checked_at>=now-INTERVAL '1 hour') AS checked60,
        count(*) FILTER(WHERE minutes<=60 AND checked_at>=now-INTERVAL '2 hours') AS checked120,
        count(*) FILTER(WHERE minutes=15) AS fresh,
        count(*) FILTER(WHERE minutes=15 AND checked_at>=now-INTERVAL '15 minutes') AS checked15,
        count(*) FILTER(WHERE minutes=30) AS priority,
        count(*) FILTER(WHERE minutes=30 AND checked_at>=now-INTERVAL '30 minutes') AS checked30,
        count(*) FILTER(WHERE minutes<=60 AND checked_at IS NULL) AS firstPending,
        count(*) FILTER(WHERE minutes<=60 AND (checked_at IS NULL OR
              checked_at<now-minutes*INTERVAL '1 minute')) AS late
        FROM hub_poll_queue""")
    metrics = dict(zip((c[0] for c in result.description),result.fetchone()))
    # New dispatches and priority rules go first. Keep a share for older
    # unregistered numbers and missing delivery histories under sustained load.
    rows = db.execute("""WITH ranked AS (
        SELECT *, row_number() OVER (PARTITION BY minutes>60 ORDER BY
            CASE WHEN minutes=15 THEN 0 WHEN minutes=30 THEN 1 ELSE 2 END,
            checked_at NULLS FIRST, shipped_at DESC,number) AS pos
        FROM hub_poll_queue WHERE ready)
        SELECT number,物流商,C端承运商,carrier,last_event,last_status,conflict
        FROM ranked ORDER BY pos*IF(minutes>60,19,1),minutes,number LIMIT ?""",[limit]).fetchall()
    stats.update(remaining=max(0,metrics.pop("waiting")-len(rows)), filled=0, coverage=metrics)
    return rows


def known_carriers(db, rows):
    # Once per day stagger revalidation. Never skip registry resolution for
    # ambiguous, new, recently failed or unconfirmed numbers.
    if not rows or "registered_codes" not in core.columns(db,tf.TABLE):
        return {}
    eligible = [n for n,_,_,carrier,event,_,conflict in rows if not conflict and carrier and event]
    known = dict(db.execute("""SELECT number,carrier FROM trk_verification
        WHERE number IN (SELECT unnest(?::VARCHAR[])) AND outcome='verified'
        AND registered_codes=cast(carrier AS VARCHAR)
        AND checked_at>=timezone('Asia/Shanghai',current_timestamp)-interval '1 day'
        AND hash(number)%24<>hour(timezone('Asia/Shanghai',current_timestamp))""",[eligible]).fetchall())
    return {n:c for n,_,_,c,*_ in rows if n in known and known[n]==c}
