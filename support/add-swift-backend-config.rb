#!/usr/bin/env ruby
# frozen_string_literal: true

# RETIRED: Debug-Swift, Release-Swift, and the Columba-Swift scheme encoded the
# obsolete assumption that a build configuration selected background hosting.
abort <<~MESSAGE
  support/add-swift-backend-config.rb is retired and made no changes.
  Use the single ColumbaApp target and Columba scheme. To repair the graph, run:
    ruby support/configure-unified-hosting.rb
MESSAGE
