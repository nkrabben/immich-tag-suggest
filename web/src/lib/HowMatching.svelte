<script lang="ts"></script>

<details class="card how">
  <summary>How matching works: average look or learned boundary?</summary>
  <p>Immich turns every photo into a list of numbers that describes what's in it, so similar photos get similar
    numbers. For each tag there are two ways to use them:</p>
  <h3>Average look <span class="muted">(centroid)</span></h3>
  <p>Averages the tag's photos into one “typical photo”, pushes it away from the average of the ones you rejected,
    and suggests whatever is most similar to that.</p>
  <ul>
    <li>Works from 3 photos.</li>
    <li>Best when the tag has one look: a particular dog, sunsets, receipts.</li>
    <li>Weak when it has several. The average of beach, cabin and airport photos under <em>Holiday</em> resembles none of them.</li>
    <li>Score: similarity to the typical photo. Unrelated photos can still score fairly high.</li>
  </ul>
  <h3>Learned boundary <span class="muted">(logistic regression)</span></h3>
  <p>Compares the tag's photos with the ones you rejected and a random sample of untagged photos, and learns which
    traits tell them apart. Each rejection counts three times as much as a random photo.</p>
  <ul>
    <li>Wants 20 or more photos. With fewer it latches onto coincidences.</li>
    <li>Best for varied tags, and for look-alikes: it can learn that your cat isn't every cat.</li>
    <li>Gains the most from rejections, so reject near misses instead of skipping them.</li>
    <li>If many photos that belong to the tag are still untagged, some land in the “not this” sample and make it stricter.</li>
    <li>Score: confidence from 0 to 1.</li>
  </ul>
  <h3>Which one?</h3>
  <p><strong>Auto</strong> uses average look below 20 photos and learned boundary from 20 up. Change it only if a tag
    does badly: try average look when a big tag misses obvious matches, learned boundary when a small tag keeps
    suggesting the same wrong thing.</p>
  <p><strong>Threshold</strong> is the lowest score that gets suggested. Auto picks one that would have found about 80%
    of the photos already tagged. Raise it for fewer, surer suggestions. The two strategies' scores aren't on the same scale.</p>
</details>

<style>
  .how { margin: 1rem 0; max-width: 48rem; }
  .how summary { cursor: pointer; font-weight: 500; }
  .how h3 { font-size: 1rem; margin: 1rem 0 .25rem; }
  .how p, .how ul { margin: .4rem 0; line-height: 1.5; }
  .how ul { padding-left: 1.2rem; }
</style>
