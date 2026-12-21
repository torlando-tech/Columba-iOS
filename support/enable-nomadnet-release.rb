#!/usr/bin/env ruby
# frozen_string_literal: true

warn <<~MESSAGE
  support/enable-nomadnet-release.rb is retired because legacy configuration
  variants are no longer part of the Columba project. Use the single ColumbaApp
  target and Columba scheme; reconcile with:
    ruby support/configure-unified-hosting.rb
MESSAGE
exit 1
